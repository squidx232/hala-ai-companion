#ifndef __PC_CONTROLLER_H__
#define __PC_CONTROLLER_H__

#include "board.h"
#include "display.h"
#include "mcp_server.h"

#include <arpa/inet.h>
#include <atomic>
#include <cJSON.h>
#include <cerrno>
#include <cstring>
#include <esp_log.h>
#include <esp_netif.h>
#include <esp_timer.h>
#include <fcntl.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <mutex>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <string>
#include <sys/socket.h>
#include <unistd.h>

class PcController {
private:
    static constexpr const char* TAG = "PcController";
    static constexpr uint16_t kControlPort = 8002;

    int listen_fd_ = -1;
    std::atomic<bool> radio_playing_{false};
    int client_fd_ = -1;
    std::mutex mutex_;

    // Focus / countdown timer state
    esp_timer_handle_t focus_timer_ = nullptr;
    int64_t timer_end_us_ = 0;
    std::string timer_label_;

    void EnsureServerLocked() {
        if (listen_fd_ >= 0) {
            return;
        }
        int sock = socket(AF_INET, SOCK_STREAM, 0);
        if (sock < 0) {
            return;
        }
        int reuse = 1;
        setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
        int flags = fcntl(sock, F_GETFL, 0);
        if (flags >= 0) {
            fcntl(sock, F_SETFL, flags | O_NONBLOCK);
        }
        struct sockaddr_in addr = {};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(kControlPort);
        addr.sin_addr.s_addr = htonl(INADDR_ANY);
        if (bind(sock, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) < 0 ||
            listen(sock, 1) < 0) {
            close(sock);
            return;
        }
        listen_fd_ = sock;
        ESP_LOGI(TAG, "PC control TCP server listening on port %u", kControlPort);
    }

    void AcceptClientLocked() {
        EnsureServerLocked();
        if (listen_fd_ < 0) {
            return;
        }
        struct sockaddr_in client_addr = {};
        socklen_t client_len = sizeof(client_addr);
        int new_fd = accept(listen_fd_, reinterpret_cast<struct sockaddr*>(&client_addr), &client_len);
        while (new_fd >= 0) {
            if (client_fd_ >= 0) {
                close(client_fd_);
            }
            int nodelay = 1;
            setsockopt(new_fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
            struct timeval tv = {.tv_sec = 2, .tv_usec = 0};
            setsockopt(new_fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
            setsockopt(new_fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
            client_fd_ = new_fd;
            ESP_LOGI(TAG, "PC control client connected: %s:%u",
                     inet_ntoa(client_addr.sin_addr), ntohs(client_addr.sin_port));
            client_len = sizeof(client_addr);
            new_fd = accept(listen_fd_, reinterpret_cast<struct sockaddr*>(&client_addr), &client_len);
        }
    }

    std::string SendCommand(cJSON* cmd) {
        char* raw = cJSON_PrintUnformatted(cmd);
        if (raw == nullptr) {
            return "{\"ok\":false,\"error\":\"json_encode_failed\"}";
        }
        std::string payload(raw);
        cJSON_free(raw);
        payload.push_back('\n');

        std::lock_guard<std::mutex> lock(mutex_);
        AcceptClientLocked();
        if (client_fd_ < 0) {
            return "{\"ok\":false,\"error\":\"PC companion script (tcp_audio_player.py) is not connected\"}";
        }

        size_t sent_total = 0;
        while (sent_total < payload.size()) {
            ssize_t n = send(client_fd_, payload.data() + sent_total, payload.size() - sent_total, 0);
            if (n <= 0) {
                close(client_fd_);
                client_fd_ = -1;
                return "{\"ok\":false,\"error\":\"Lost connection to PC companion script\"}";
            }
            sent_total += static_cast<size_t>(n);
        }

        // Read single-line JSON response from PC
        std::string resp;
        char ch = 0;
        while (resp.size() < 2048) {
            ssize_t n = recv(client_fd_, &ch, 1, 0);
            if (n <= 0) {
                if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
                    close(client_fd_);
                    client_fd_ = -1;
                }
                break;
            }
            if (ch == '\n') {
                break;
            }
            resp.push_back(ch);
        }
        return resp.empty() ? "{\"ok\":true}" : resp;
    }

public:
    PcController() {
        // Wait until Wi-Fi / lwIP netif is up before opening any sockets.
        xTaskCreate(
            [](void* arg) {
                auto* self = static_cast<PcController*>(arg);
                while (true) {
                    esp_netif_t* netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
                    if (netif != nullptr && esp_netif_is_netif_up(netif)) {
                        std::lock_guard<std::mutex> lock(self->mutex_);
                        self->AcceptClientLocked();
                    }
                    vTaskDelay(pdMS_TO_TICKS(500));
                }
            },
            "pc_ctrl_accept", 4096, this, 1, nullptr);

        auto& mcp_server = McpServer::GetInstance();

        mcp_server.AddTool(
            "self.pc.open_url",
            "Open a website URL in the user's Windows PC default browser (e.g. https://youtube.com, https://github.com).",
            PropertyList({
                Property("url", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "open_url");
                cJSON_AddStringToObject(cmd, "url", properties["url"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.web_search",
            "Search the web on the user's Windows PC browser. engine can be 'google', 'youtube', 'bing', or 'github'.",
            PropertyList({
                Property("query", kPropertyTypeString),
                Property("engine", kPropertyTypeString, std::string("google")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "web_search");
                cJSON_AddStringToObject(cmd, "query", properties["query"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "engine", properties["engine"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.open_app",
            "Open a Windows application on the user's PC by name (e.g. 'chrome', 'edge', 'spotify', 'vlc', 'discord', 'notepad', 'calculator', 'vscode', 'explorer', 'terminal', 'settings').",
            PropertyList({
                Property("app", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "open_app");
                cJSON_AddStringToObject(cmd, "app", properties["app"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.play_music",
            "Play or search music on the user's Windows PC. app can be 'anghami', 'spotify', 'youtube', 'youtube_music', or 'mp3' (downloads free YouTube audio as MP3 and plays it directly).",
            PropertyList({
                Property("query", kPropertyTypeString),
                Property("app", kPropertyTypeString, std::string("youtube")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "play_music");
                cJSON_AddStringToObject(cmd, "query", properties["query"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "app", properties["app"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.clipboard",
            "Read or write the Windows PC clipboard. action: 'get' or 'set'.",
            PropertyList({
                Property("action", kPropertyTypeString),
                Property("text", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "clipboard");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "text", properties["text"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.save_note",
            "Save a quick voice note or summary to a text/markdown file on the user's Windows PC.",
            PropertyList({
                Property("title", kPropertyTypeString),
                Property("content", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "save_note");
                cJSON_AddStringToObject(cmd, "title", properties["title"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "content", properties["content"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.timer.set",
            "Set a countdown / focus timer on Hala. Provide seconds (e.g. 300 for 5 minutes) and optional label.",
            PropertyList({
                Property("seconds", kPropertyTypeInteger, 1, 86400),
                Property("label", kPropertyTypeString, std::string("Focus Timer")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                int seconds = properties["seconds"].value<int>();
                std::string label = properties["label"].value<std::string>();
                if (focus_timer_ == nullptr) {
                    esp_timer_create_args_t args = {
                        .callback = [](void* arg) {
                            auto* self = static_cast<PcController*>(arg);
                            self->timer_end_us_ = 0;
                            std::string msg = "Time's up: " + self->timer_label_;
                            if (auto* disp = Board::GetInstance().GetDisplay()) {
                                disp->ShowNotification(msg.c_str(), 8000);
                            }
                        },
                        .arg = this,
                        .dispatch_method = ESP_TIMER_TASK,
                        .name = "hala_timer",
                        .skip_unhandled_events = true,
                    };
                    esp_timer_create(&args, &focus_timer_);
                } else {
                    esp_timer_stop(focus_timer_);
                }
                timer_label_ = label;
                timer_end_us_ = esp_timer_get_time() + static_cast<int64_t>(seconds) * 1000000LL;
                esp_timer_start_once(focus_timer_, static_cast<uint64_t>(seconds) * 1000000ULL);
                if (auto* disp = Board::GetInstance().GetDisplay()) {
                    std::string notif = label + ": " + std::to_string(seconds) + "s";
                    disp->ShowNotification(notif.c_str(), 4000);
                }
                return "{\"ok\":true,\"seconds\":" + std::to_string(seconds) + "}";
            });

        mcp_server.AddTool(
            "self.timer.status",
            "Check remaining time on the active Hala focus timer.",
            PropertyList(),
            [this](const PropertyList& properties) -> ReturnValue {
                if (timer_end_us_ <= 0) {
                    return "{\"active\":false}";
                }
                int64_t rem = (timer_end_us_ - esp_timer_get_time()) / 1000000LL;
                if (rem <= 0) {
                    return "{\"active\":false}";
                }
                return "{\"active\":true,\"remaining_seconds\":" + std::to_string(rem) +
                       ",\"label\":\"" + timer_label_ + "\"}";
            });

        mcp_server.AddTool(
            "self.timer.cancel",
            "Cancel the active Hala focus timer.",
            PropertyList(),
            [this](const PropertyList& properties) -> ReturnValue {
                if (focus_timer_ != nullptr) {
                    esp_timer_stop(focus_timer_);
                }
                timer_end_us_ = 0;
                return "{\"ok\":true}";
            });

        mcp_server.AddTool(
            "self.pc.library_list",
            "List all books, documents, saved webpages, and music/audio files in Hala's personal library.",
            PropertyList(),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "library_list");
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.library_read",
            "Read a page (~1200 chars) from a book, PDF, or saved webpage in Hala's library, or search inside it for a keyword/chapter.",
            PropertyList({
                Property("name", kPropertyTypeString),
                Property("page", kPropertyTypeInteger, 1, 10000),
                Property("search", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "library_read");
                cJSON_AddStringToObject(cmd, "name", properties["name"].value<std::string>().c_str());
                cJSON_AddNumberToObject(cmd, "page", properties["page"].value<int>());
                cJSON_AddStringToObject(cmd, "search", properties["search"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.library_play",
            "Play a music or audio file from Hala's library by name.",
            PropertyList({
                Property("name", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "library_play");
                cJSON_AddStringToObject(cmd, "name", properties["name"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.read_webpage",
            "Fetch a webpage URL, extract its clean readable text, and return a page (~1200 chars) so Hala can read or summarize it.",
            PropertyList({
                Property("url", kPropertyTypeString),
                Property("page", kPropertyTypeInteger, 1, 500),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "read_webpage");
                cJSON_AddStringToObject(cmd, "url", properties["url"].value<std::string>().c_str());
                cJSON_AddNumberToObject(cmd, "page", properties["page"].value<int>());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.sleep_mode",
            "Start or stop Hala's sleeping mode with soothing background ambient sound. mode: '1' (Rain), '2' (Ocean), '3' (Night Pink Noise), 'custom', or 'off'. Optional minutes sets auto-stop timer.",
            PropertyList({
                Property("mode", kPropertyTypeString),
                Property("minutes", kPropertyTypeInteger, 30, 0, 480),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "sleep_mode");
                cJSON_AddStringToObject(cmd, "mode", properties["mode"].value<std::string>().c_str());
                cJSON_AddNumberToObject(cmd, "minutes", properties["minutes"].value<int>());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.media_control",
            "Control media playback or volume on the user's Windows PC. action must be one of: 'play_pause', 'next', 'previous', 'stop', 'volume_up', 'volume_down', 'mute'.",
            PropertyList({
                Property("action", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "media_control");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.window_control",
            "Control Windows application windows. action: 'maximize', 'minimize', 'restore', 'close', 'focus', 'snap_left', 'snap_right', 'fullscreen' (F11), 'switch' (Alt+Tab), or 'list' (list open windows). Optional title matches a window by partial title.",
            PropertyList({
                Property("action", kPropertyTypeString),
                Property("title", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "window_control");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "title", properties["title"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.mouse",
            "Control the PC mouse cursor. action: 'info' (returns screen size & cursor x,y), 'move' (absolute x,y), 'move_by' (relative dx=x, dy=y), 'click', 'double_click', 'right_click', or 'scroll' (delta positive=up, negative=down). x,y optional for click.",
            PropertyList({
                Property("action", kPropertyTypeString),
                Property("x", kPropertyTypeInteger, -1),
                Property("y", kPropertyTypeInteger, -1),
                Property("delta", kPropertyTypeInteger, 0),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "mouse");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                cJSON_AddNumberToObject(cmd, "x", properties["x"].value<int>());
                cJSON_AddNumberToObject(cmd, "y", properties["y"].value<int>());
                cJSON_AddNumberToObject(cmd, "delta", properties["delta"].value<int>());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.keyboard",
            "Type text or press keys/hotkeys on the PC. action: 'type' (types text), 'press' (single key like 'enter','space','tab','escape','backspace','up','down','left','right','f11'), or 'hotkey' (combo like 'ctrl+c','ctrl+v','ctrl+t','ctrl+w','ctrl+l','alt+tab','win+d','shift+n').",
            PropertyList({
                Property("action", kPropertyTypeString),
                Property("text", kPropertyTypeString, std::string("")),
                Property("keys", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "keyboard");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "text", properties["text"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "keys", properties["keys"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.system_action",
            "Perform a safe Windows system action on the user's PC. action must be one of: 'lock', 'minimize_all', 'task_manager', 'screenshot'.",
            PropertyList({
                Property("action", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "system_action");
                cJSON_AddStringToObject(cmd, "control", properties["action"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.ask_qwen",
            "Ask the user's Kaggle Qwen 2.5 32B model for deep reasoning, coding, math, or detailed analysis, then summarize the answer aloud.",
            PropertyList({
                Property("prompt", kPropertyTypeString),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "ask_qwen");
                cJSON_AddStringToObject(cmd, "prompt", properties["prompt"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.voice_fx",
            "Control Hala's PC speaker Voice FX and Sleep mixer by voice. voice_fx: 'normal', 'calm', 'radio', 'telephone', 'dreamy', 'lofi', or '' to keep. fx_mix: 0-100 (-1 to keep). voice_pace: 75-115 percent (-1 to keep). sleep_vol: 0-100 (-1 to keep). tone_hz: 180-3500 (-1 to keep).",
            PropertyList({
                Property("voice_fx", kPropertyTypeString, std::string("")),
                Property("fx_mix", kPropertyTypeInteger, -1, -1, 100),
                Property("voice_pace", kPropertyTypeInteger, -1, -1, 115),
                Property("sleep_vol", kPropertyTypeInteger, -1, -1, 100),
                Property("tone_hz", kPropertyTypeInteger, -1, -1, 3500),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "voice_fx");
                cJSON_AddStringToObject(cmd, "voice_fx", properties["voice_fx"].value<std::string>().c_str());
                cJSON_AddNumberToObject(cmd, "fx_mix", properties["fx_mix"].value<int>());
                cJSON_AddNumberToObject(cmd, "voice_pace", properties["voice_pace"].value<int>());
                cJSON_AddNumberToObject(cmd, "sleep_vol", properties["sleep_vol"].value<int>());
                cJSON_AddNumberToObject(cmd, "tone_hz", properties["tone_hz"].value<int>());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.prayer_times",
            "Get today's Islamic prayer times (Fajr, Sunrise, Dhuhr, Asr, Maghrib, Isha) and the next upcoming prayer with countdown. Optional city and country (auto-detected if omitted).",
            PropertyList({
                Property("city", kPropertyTypeString, std::string("")),
                Property("country", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "prayer_times");
                cJSON_AddStringToObject(cmd, "city", properties["city"].value<std::string>().c_str());
                cJSON_AddStringToObject(cmd, "country", properties["country"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.azkar_mode",
            "Turn Azkar mode on or off by voice. mode: 'morning', 'evening', 'sleep', 'auto' (picks morning/evening by time of day), or 'off'. Returns authentic Azkar with counts to recite calmly.",
            PropertyList({
                Property("mode", kPropertyTypeString, std::string("auto")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "azkar_mode");
                cJSON_AddStringToObject(cmd, "mode", properties["mode"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                return res;
            });

        mcp_server.AddTool(
            "self.pc.radio",
            "Search and stream online radio stations on the PC/Hala Hub by voice, or stop playback. control: 'play' (searches query and streams best match), 'search' (list matching stations), 'stop', or 'status'.",
            PropertyList({
                Property("control", kPropertyTypeString),
                Property("query", kPropertyTypeString, std::string("")),
            }),
            [this](const PropertyList& properties) -> ReturnValue {
                const std::string ctrl = properties["control"].value<std::string>();
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "radio");
                cJSON_AddStringToObject(cmd, "control", ctrl.c_str());
                cJSON_AddStringToObject(cmd, "query", properties["query"].value<std::string>().c_str());
                std::string res = SendCommand(cmd);
                cJSON_Delete(cmd);
                if (ctrl == "stop") {
                    radio_playing_.store(false);
                } else if (ctrl == "play" && res.find("\"ok\":true") != std::string::npos) {
                    radio_playing_.store(true);
                } else if (ctrl == "play" && res.find("\"ok\": true") != std::string::npos) {
                    radio_playing_.store(true);
                }
                return res;
            });
    }

    bool StopRadioIfPlaying() {
        if (!radio_playing_.exchange(false)) {
            return false;
        }
        // Dispatch stop command off the button callback so UI stays instant.
        xTaskCreate(
            [](void* arg) {
                auto* self = static_cast<PcController*>(arg);
                cJSON* cmd = cJSON_CreateObject();
                cJSON_AddStringToObject(cmd, "action", "radio");
                cJSON_AddStringToObject(cmd, "control", "stop");
                self->SendCommand(cmd);
                cJSON_Delete(cmd);
                vTaskDelete(nullptr);
            },
            "stop_radio", 3072, this, 3, nullptr);
        return true;
    }
};

#endif // __PC_CONTROLLER_H__
