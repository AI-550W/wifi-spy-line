/* ESP32-S3 CSI 采集节点（wifi-spy-line 下篇配套固件）
 *
 * 做的事：
 *  1. 以 STA 身份连上 2.4GHz WiFi（wifi_config.h 里的 WIFI_SSID / WIFI_PASS）；
 *  2. 打开 WiFi CSI，注册接收回调：每收到一个发给本机的数据包，驱动就交出一帧 CSI；
 *  3. 把每帧 CSI 压成「标量 rssi + 子载波幅度数组 amp」，按 UDP JSON 广播到 5005 端口；
 *     笔记本上的 02-esp32-csi 程序监听 5005（UdpCsiBackend）即可。
 *
 * 注意：CSI 只在「收到包」时产生。笔记本程序收到 hello 后会按 50Hz 往本板 5004 端口
 * 发探测包（1 字节 "p"），板子收到探测包 → 触发 CSI → 回一帧 JSON，形成 50 帧/秒的闭环。
 * 板子每 1 秒也会广播一条 {"hello":"csi-node","ip":"..."}，让电脑知道板子在局域网里的地址。
 *
 * 协议（与 02-esp32-csi/README.md 一致）：
 *   {"seq":128,"ts":12.345,"rssi":-48.52,"amp":[12.3,11.8,...]}
 *   其中 rssi = 20*log10(mean(前 64 个子载波))：HT 帧 128 个值 = 前 64（L-LTF）+ 后 64（HT-LTF），
 *   后 64 个的幅度随接收增益档位整体跳 5~10dB，前半段在三档间稳定（±0.3dB），所以标量只用前半段。
 */
#include <string.h>
#include <stdio.h>
#include <math.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"
#include "lwip/inet.h"

#include "wifi_config.h"

#define CSI_UDP_PORT      5005
#define PROBE_UDP_PORT    5004
#define HELLO_PERIOD_MS   1000
#define MAX_SUB           128      /* 子载波数量上限（20MHz 一般 64 个） */
#define RAW_MAX           (MAX_SUB * 2)
#define Q_LEN             16

static const char *TAG = "csi-node";

typedef struct {
    uint16_t len;      /* CSI buf 字节数（每 2 字节 = 1 个子载波的 imag/real） */
    int8_t rssi;       /* 驱动给的包级 RSSI（dBm） */
    uint16_t sig_len;  /* 802.11 帧长（含 FCS，用于区分探测包与信标/背景帧） */
    uint8_t rate;      /* 速率索引 */
    uint8_t mcs;       /* MCS 索引 */
    uint8_t sig_mode;  /* 0=非 HT，1=HT */
    uint32_t ts_ms;    /* 开机以来的毫秒数 */
    int8_t buf[RAW_MAX];
} csi_frame_t;

static QueueHandle_t s_queue;
static volatile bool s_got_ip;
static char s_ip[16] = "0.0.0.0";

/* CSI 接收回调：由 WiFi 驱动在收到包时调用，必须快速返回，只做拷贝入队 */
static void csi_rx_cb(void *ctx, wifi_csi_info_t *info)
{
    (void)ctx;
    if (!info || !info->buf || info->len == 0) {
        return;
    }
    csi_frame_t f;
    f.len = (info->len > RAW_MAX) ? (uint16_t)RAW_MAX : (uint16_t)info->len;
    f.rssi = info->rx_ctrl.rssi;
    f.sig_len = (uint16_t)info->rx_ctrl.sig_len;
    f.rate = (uint8_t)info->rx_ctrl.rate;
    f.mcs = (uint8_t)info->rx_ctrl.mcs;
    f.sig_mode = (uint8_t)info->rx_ctrl.sig_mode;
    f.ts_ms = (uint32_t)(esp_timer_get_time() / 1000);
    memcpy(f.buf, info->buf, f.len);
    (void)xQueueSend(s_queue, &f, 0);   /* 队列满则丢帧，绝不阻塞 WiFi 任务 */
}

static void send_json(int fd, struct sockaddr_in *dst, const char *buf, int n)
{
    (void)sendto(fd, buf, n, 0, (const struct sockaddr *)dst, sizeof(*dst));
}

/* 发送任务：出队 → 算幅度/标量 → 拼 JSON → 广播；空闲时每秒广播一次 hello */
static void csi_sender_task(void *arg)
{
    (void)arg;
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) {
        ESP_LOGE(TAG, "socket 创建失败");
        vTaskDelete(NULL);
        return;
    }
    int bc = 1;
    setsockopt(fd, SOL_SOCKET, SO_BROADCAST, &bc, sizeof(bc));

    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons(CSI_UDP_PORT);
    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);

    static char json[1280];
    csi_frame_t f;
    int64_t last_hello = 0;

    for (;;) {
        if (xQueueReceive(s_queue, &f, pdMS_TO_TICKS(200)) == pdTRUE) {
            int nsub = f.len / 2;
            if (nsub > MAX_SUB) {
                nsub = MAX_SUB;
            }
            if (nsub > 0) {
                float amp[MAX_SUB];
                float sum = 0.0f;
                for (int i = 0; i < nsub; i++) {
                    /* 每个子载波 2 字节：imag, real（顺序对幅度无影响） */
                    float a = (float)f.buf[2 * i];
                    float b = (float)f.buf[2 * i + 1];
                    amp[i] = sqrtf(a * a + b * b);
                }
                /* 标量只用前 64 个（L-LTF）：HT 帧后半段（HT-LTF）幅度随增益档位跳 5~10dB，会误报 */
                int n_scalar = (nsub > 64) ? 64 : nsub;
                for (int i = 0; i < n_scalar; i++) {
                    sum += amp[i];
                }
                float mean = sum / (float)n_scalar;
                float scalar = (mean > 0.01f) ? 20.0f * log10f(mean) : -99.0f;

                int p = snprintf(json, sizeof(json),
                                 "{\"seq\":%lu,\"ts\":%.3f,\"rssi\":%.2f,"
                                 "\"drssi\":%d,\"sig\":%u,\"rate\":%u,\"mcs\":%u,\"mode\":%u,\"amp\":[",
                                 (unsigned long)f.ts_ms, (double)f.ts_ms / 1000.0, (double)scalar,
                                 (int)f.rssi, (unsigned)f.sig_len, (unsigned)f.rate,
                                 (unsigned)f.mcs, (unsigned)f.sig_mode);
                for (int i = 0; i < nsub && p < (int)sizeof(json) - 12; i++) {
                    p += snprintf(json + p, sizeof(json) - p, "%s%.1f",
                                  (i == 0) ? "" : ",", (double)amp[i]);
                }
                p += snprintf(json + p, sizeof(json) - p, "]}");
                if (s_got_ip) {
                    send_json(fd, &dst, json, p);
                }
            }
        }

        int64_t now = esp_timer_get_time() / 1000;
        if (s_got_ip && (now - last_hello) >= HELLO_PERIOD_MS) {
            last_hello = now;
            char h[96];
            int n = snprintf(h, sizeof(h), "{\"hello\":\"csi-node\",\"ip\":\"%s\"}", s_ip);
            send_json(fd, &dst, h, n);
        }
    }
}

/* 探测包接收任务：收到电脑发来的 UDP 包本身就会触发 CSI 回调，这里只需把包读掉 */
static void probe_rx_task(void *arg)
{
    (void)arg;
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) {
        ESP_LOGE(TAG, "probe socket 创建失败");
        vTaskDelete(NULL);
        return;
    }
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons(PROBE_UDP_PORT);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        ESP_LOGE(TAG, "probe bind %d 失败", PROBE_UDP_PORT);
        vTaskDelete(NULL);
        return;
    }
    char b[64];
    for (;;) {
        (void)recvfrom(fd, b, sizeof(b), 0, NULL, NULL);
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_got_ip = false;
        ESP_LOGW(TAG, "WiFi 断开，1 秒后重连…");
        vTaskDelay(pdMS_TO_TICKS(1000));
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        snprintf(s_ip, sizeof(s_ip), IPSTR, IP2STR(&e->ip_info.ip));
        s_got_ip = true;
        ESP_LOGI(TAG, "已连上 WiFi，本板 IP: %s，开始 CSI 采集（探测端口 UDP %d）", s_ip, PROBE_UDP_PORT);
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "wifi-spy-line CSI 节点启动（ESP32-S3）");

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init_cfg));

    s_queue = xQueueCreate(Q_LEN, sizeof(csi_frame_t));
    if (!s_queue) {
        ESP_LOGE(TAG, "队列创建失败");
        return;
    }

    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event_handler, NULL));

    wifi_config_t wc;
    memset(&wc, 0, sizeof(wc));
    strlcpy((char *)wc.sta.ssid, WIFI_SSID, sizeof(wc.sta.ssid));
    strlcpy((char *)wc.sta.password, WIFI_PASS, sizeof(wc.sta.password));

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    /* 关掉省电：省电模式下收包会被攒批，探测包 50Hz 就白搭了 */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_start());

    /* 打开 CSI：LLTF + HT-LTF，20MHz；LTF 合并保留较干净的子载波 */
    wifi_csi_config_t csi_cfg;
    memset(&csi_cfg, 0, sizeof(csi_cfg));
    csi_cfg.lltf_en = true;
    csi_cfg.htltf_en = true;
    csi_cfg.stbc_htltf2_en = true;
    csi_cfg.ltf_merge_en = true;
    csi_cfg.channel_filter_en = false;
    csi_cfg.manu_scale = false;
    csi_cfg.shift = 0;
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(csi_rx_cb, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));

    xTaskCreate(csi_sender_task, "csi_tx", 4096, NULL, 5, NULL);
    xTaskCreate(probe_rx_task, "probe_rx", 3072, NULL, 4, NULL);

    ESP_LOGI(TAG, "初始化完成，等待 WiFi 连接…（SSID 长度 %d）", (int)strlen(WIFI_SSID));
}
