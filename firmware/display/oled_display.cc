#include "oled_display.h"
#include "assets/lang_config.h"
#include "lvgl_font.h"
#include "lvgl_theme.h"
#include "settings.h"

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <string>

#include <esp_err.h>
#include <esp_log.h>
#include <esp_lvgl_port.h>
#include <material_symbols.h>
#include <noto_emoji.h>

#define TAG "OledDisplay"

LV_FONT_DECLARE(BUILTIN_TEXT_FONT);
LV_FONT_DECLARE(BUILTIN_ICON_FONT);
LV_FONT_DECLARE(font_material_symbols_30_1);
LV_FONT_DECLARE(font_noto_emoji_30_1);

OledDisplay::OledDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                         int width, int height, bool mirror_x, bool mirror_y)
    : panel_io_(panel_io), panel_(panel) {
    width_ = width;
    height_ = height;

    auto text_font = std::make_shared<LvglBuiltInFont>(&BUILTIN_TEXT_FONT);
    auto icon_font = std::make_shared<LvglBuiltInFont>(&BUILTIN_ICON_FONT);
    auto large_icon_font = std::make_shared<LvglBuiltInFont>(&font_material_symbols_30_1);
    auto emoji_font = std::make_shared<LvglBuiltInFont>(&font_noto_emoji_30_1);

    auto dark_theme = new LvglTheme("dark");
    dark_theme->set_text_font(text_font);
    dark_theme->set_icon_font(icon_font);
    dark_theme->set_large_icon_font(large_icon_font);
    dark_theme->set_emoji_font(emoji_font);

    auto& theme_manager = LvglThemeManager::GetInstance();
    theme_manager.RegisterTheme("dark", dark_theme);
    current_theme_ = dark_theme;

    ESP_LOGI(TAG, "Initialize LVGL");
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    port_cfg.task_priority = 1;
    port_cfg.task_stack = 6144;
#if CONFIG_SOC_CPU_CORES_NUM > 1
    port_cfg.task_affinity = 1;
#endif
    lvgl_port_init(&port_cfg);

    ESP_LOGI(TAG, "Adding OLED display");
    const lvgl_port_display_cfg_t display_cfg = {
        .io_handle = panel_io_,
        .panel_handle = panel_,
        .control_handle = nullptr,
        .buffer_size = static_cast<uint32_t>(width_ * height_),
        .double_buffer = false,
        .trans_size = 0,
        .hres = static_cast<uint32_t>(width_),
        .vres = static_cast<uint32_t>(height_),
        .monochrome = true,
        .rotation =
            {
                .swap_xy = false,
                .mirror_x = mirror_x,
                .mirror_y = mirror_y,
            },
        .flags =
            {
                .buff_dma = 1,
                .buff_spiram = 0,
                .sw_rotate = 0,
                .full_refresh = 0,
                .direct_mode = 0,
            },
    };

    display_ = lvgl_port_add_disp(&display_cfg);
    if (display_ == nullptr) {
        ESP_LOGE(TAG, "Failed to add display");
        return;
    }

    // Note: SetupUI() should be called by Application::Initialize(), not in constructor
    // to ensure lvgl objects are created after the display is fully initialized.
}

void OledDisplay::SetupUI() {
    // Prevent duplicate calls - if already called, return early
    if (setup_ui_called_) {
        ESP_LOGW(TAG, "SetupUI() called multiple times, skipping duplicate call");
        return;
    }

    Display::SetupUI();  // Mark SetupUI as called
    if (height_ == 64) {
        SetupUI_128x64();
    } else {
        SetupUI_128x32();
    }
}

OledDisplay::~OledDisplay() {
    CancelPendingChatClear();
    if (boot_timer_ != nullptr) {
        lv_timer_delete(boot_timer_);
        boot_timer_ = nullptr;
    }
    if (boot_overlay_ != nullptr) {
        lv_obj_del(boot_overlay_);
        boot_overlay_ = nullptr;
    }
    if (face_timer_ != nullptr) {
        lv_timer_delete(face_timer_);
        face_timer_ = nullptr;
    }
    if (content_ != nullptr) {
        lv_obj_del(content_);
    }

    bool is_128x64_layout = (top_bar_ != nullptr);
    if (status_bar_ != nullptr && is_128x64_layout) {
        status_label_ = nullptr;
        notification_label_ = nullptr;
        lv_obj_del(status_bar_);
    }
    if (top_bar_ != nullptr) {
        network_label_ = nullptr;
        mute_label_ = nullptr;
        battery_label_ = nullptr;
        lv_obj_del(top_bar_);
    }
    if (side_bar_ != nullptr) {
        if (!is_128x64_layout) {
            status_label_ = nullptr;
            notification_label_ = nullptr;
            network_label_ = nullptr;
            mute_label_ = nullptr;
            battery_label_ = nullptr;
        }
        lv_obj_del(side_bar_);
    }
    if (container_ != nullptr) {
        lv_obj_del(container_);
    }

    if (panel_ != nullptr) {
        esp_lcd_panel_del(panel_);
    }
    if (panel_io_ != nullptr) {
        esp_lcd_panel_io_del(panel_io_);
    }
    lvgl_port_deinit();
}

bool OledDisplay::Lock(int timeout_ms) { return lvgl_port_lock(timeout_ms); }

void OledDisplay::Unlock() { lvgl_port_unlock(); }

void OledDisplay::SetStatus(const char* status) {
    if (status == nullptr) {
        return;
    }
    if (strcmp(status, Lang::Strings::LISTENING) == 0) {
        face_state_ = FaceState::kListening;
        LvglDisplay::SetStatus(status);
        return;
    }
    if (strcmp(status, Lang::Strings::SPEAKING) == 0) {
        face_state_ = FaceState::kSpeaking;
        LvglDisplay::SetStatus(status);
        return;
    }
    if (strcmp(status, Lang::Strings::CONNECTING) == 0) {
        face_state_ = FaceState::kConnecting;
        LvglDisplay::SetStatus(status);
        return;
    }
    face_state_ = FaceState::kIdle;
    if (strcmp(status, Lang::Strings::STANDBY) == 0) {
        LvglDisplay::SetStatus("Hala");
        return;
    }
    if (strlen(status) == 5 && status[2] == ':') {
        std::string branded = std::string(status) + " | Hala";
        LvglDisplay::SetStatus(branded.c_str());
        return;
    }
    LvglDisplay::SetStatus(status);
}

void OledDisplay::SetChatMessage(const char* role, const char* content) {
    DisplayLockGuard lock(this);
    if (chat_message_label_ == nullptr) {
        return;
    }

    // Replace all newlines with spaces; the 128x64 layout wraps text itself.
    std::string content_str = content != nullptr ? content : "";
    std::replace(content_str.begin(), content_str.end(), '\n', ' ');

    if (role != nullptr && strcmp(role, "system") == 0 &&
        content_str.find("bread-compact-wifi") != std::string::npos) {
        content_str = "Hala • @whereishassan";
    }

    if (content_str.empty()) {
        // Without a speaker the reply is only readable on the OLED, so keep the last
        // assistant message visible for a while after speaking stops instead of
        // wiping it the moment the conversation goes idle / closes the channel.
        if (assistant_message_shown_) {
            if (chat_clear_timer_ == nullptr) {
                chat_clear_timer_ = lv_timer_create(
                    [](lv_timer_t* timer) {
                        auto self = static_cast<OledDisplay*>(lv_timer_get_user_data(timer));
                        // One-shot timer: LVGL deletes it after this callback returns.
                        self->chat_clear_timer_ = nullptr;
                        self->ClearChatMessageNow();
                    },
                    kAssistantMessageHoldMs, this);
                lv_timer_set_repeat_count(chat_clear_timer_, 1);
            }
            return;
        }
        CancelPendingChatClear();
        ClearChatMessageNow();
        return;
    }

    CancelPendingChatClear();
    assistant_message_shown_ = (role != nullptr && strcmp(role, "assistant") == 0);
    ApplyChatMessage(content_str);
}

void OledDisplay::ApplyChatMessage(const std::string& content) {
    lv_anim_delete(chat_message_label_, nullptr);
    lv_obj_set_style_translate_y(chat_message_label_, 0, 0);
    lv_label_set_text(chat_message_label_, content.c_str());
    if (content_ != nullptr) {
        lv_obj_set_flex_flow(content_, LV_FLEX_FLOW_ROW);
    }
    if (content_right_ != nullptr) {
        lv_obj_remove_flag(content_right_, LV_OBJ_FLAG_HIDDEN);
    }
    if (face_brand_label_ != nullptr) {
        lv_obj_add_flag(face_brand_label_, LV_OBJ_FLAG_HIDDEN);
    }
    if (height_ == 64) {
        StartChatMessageScroll();
    }
}

void OledDisplay::ClearChatMessageNow() {
    assistant_message_shown_ = false;
    if (chat_message_label_ == nullptr) {
        return;
    }
    lv_anim_delete(chat_message_label_, nullptr);
    lv_obj_set_style_translate_y(chat_message_label_, 0, 0);
    lv_label_set_text(chat_message_label_, "");
    if (content_right_ != nullptr) {
        lv_obj_add_flag(content_right_, LV_OBJ_FLAG_HIDDEN);
    }
    if (content_ != nullptr) {
        lv_obj_set_flex_flow(content_, LV_FLEX_FLOW_COLUMN);
    }
    if (content_left_ != nullptr) {
        lv_obj_remove_flag(content_left_, LV_OBJ_FLAG_HIDDEN);
    }
    if (face_brand_label_ != nullptr) {
        lv_obj_remove_flag(face_brand_label_, LV_OBJ_FLAG_HIDDEN);
    }
}

void OledDisplay::CancelPendingChatClear() {
    if (chat_clear_timer_ != nullptr) {
        lv_timer_delete(chat_clear_timer_);
        chat_clear_timer_ = nullptr;
    }
}

void OledDisplay::StartChatMessageScroll() {
    if (content_right_ == nullptr) {
        return;
    }
    // Wrapped text that is taller than the content area slowly scrolls up, pauses
    // at the end, then restarts from the top.
    lv_obj_update_layout(content_right_);
    int32_t view_height = lv_obj_get_content_height(content_right_);
    int32_t text_height = lv_obj_get_height(chat_message_label_);
    int32_t overflow = text_height - view_height;
    if (overflow <= 0) {
        return;
    }

    constexpr int32_t kPausePx = 20;        // ~2s pause at top and bottom
    constexpr uint32_t kMsPerPixel = 100;   // ~10 px/s, roughly one line every 1.6s
    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, chat_message_label_);
    lv_anim_set_values(&a, -kPausePx, overflow + kPausePx);
    lv_anim_set_user_data(&a, reinterpret_cast<void*>(static_cast<intptr_t>(overflow)));
    lv_anim_set_custom_exec_cb(&a, [](lv_anim_t* anim, int32_t v) {
        auto max_offset = static_cast<int32_t>(reinterpret_cast<intptr_t>(lv_anim_get_user_data(anim)));
        int32_t offset = std::clamp<int32_t>(v, 0, max_offset);
        lv_obj_set_style_translate_y(static_cast<lv_obj_t*>(anim->var), -offset, 0);
    });
    lv_anim_set_duration(&a, (overflow + 2 * kPausePx) * kMsPerPixel);
    lv_anim_set_repeat_count(&a, LV_ANIM_REPEAT_INFINITE);
    lv_anim_start(&a);
}

void OledDisplay::RemoveChatMessage(const char* role, const char* content) {
    DisplayLockGuard lock(this);
    if (chat_message_label_ == nullptr || content == nullptr) {
        return;
    }
    // OLED has one text slot and does not distinguish message roles.
    std::string content_str = content;
    std::replace(content_str.begin(), content_str.end(), '\n', ' ');
    if (content_str != lv_label_get_text(chat_message_label_)) {
        return;
    }
    CancelPendingChatClear();
    ClearChatMessageNow();
}

void OledDisplay::SetupUI_128x64() {
    DisplayLockGuard lock(this);

    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    auto text_font = lvgl_theme->text_font()->font();
    auto icon_font = lvgl_theme->icon_font()->font();
    auto large_icon_font = lvgl_theme->large_icon_font()->font();

    auto screen = lv_screen_active();
    lv_obj_set_style_text_font(screen, text_font, 0);
    lv_obj_set_style_text_color(screen, lv_color_black(), 0);

    /* Container */
    container_ = lv_obj_create(screen);
    lv_obj_set_size(container_, LV_HOR_RES, LV_VER_RES);
    lv_obj_set_flex_flow(container_, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_all(container_, 0, 0);
    lv_obj_set_style_border_width(container_, 0, 0);
    lv_obj_set_style_pad_row(container_, 0, 0);

    /* Layer 1: Top bar - for status icons */
    top_bar_ = lv_obj_create(container_);
    lv_obj_set_size(top_bar_, LV_HOR_RES, 16);
    lv_obj_set_style_radius(top_bar_, 0, 0);
    lv_obj_set_style_bg_opa(top_bar_, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(top_bar_, 0, 0);
    lv_obj_set_style_pad_all(top_bar_, 0, 0);
    lv_obj_set_flex_flow(top_bar_, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(top_bar_, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER,
                          LV_FLEX_ALIGN_CENTER);
    lv_obj_set_scrollbar_mode(top_bar_, LV_SCROLLBAR_MODE_OFF);

    network_label_ = lv_label_create(top_bar_);
    lv_label_set_text(network_label_, "");
    lv_obj_set_style_text_font(network_label_, icon_font, 0);

    lv_obj_t* right_icons = lv_obj_create(top_bar_);
    lv_obj_set_size(right_icons, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_opa(right_icons, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(right_icons, 0, 0);
    lv_obj_set_style_pad_all(right_icons, 0, 0);
    lv_obj_set_flex_flow(right_icons, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(right_icons, LV_FLEX_ALIGN_END, LV_FLEX_ALIGN_CENTER,
                          LV_FLEX_ALIGN_CENTER);

    mute_label_ = lv_label_create(right_icons);
    lv_label_set_text(mute_label_, "");
    lv_obj_set_style_text_font(mute_label_, icon_font, 0);

    battery_label_ = lv_label_create(right_icons);
    lv_label_set_text(battery_label_, "");
    lv_obj_set_style_text_font(battery_label_, icon_font, 0);

    /* Layer 2: Status bar - for center text labels */
    status_bar_ = lv_obj_create(screen);
    lv_obj_set_size(status_bar_, LV_HOR_RES, 16);
    lv_obj_set_style_radius(status_bar_, 0, 0);
    lv_obj_set_style_bg_opa(status_bar_, LV_OPA_TRANSP, 0);  // Transparent background
    lv_obj_set_style_border_width(status_bar_, 0, 0);
    lv_obj_set_style_pad_all(status_bar_, 0, 0);
    lv_obj_set_scrollbar_mode(status_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(status_bar_, LV_LAYOUT_NONE, 0);  // Use absolute positioning
    lv_obj_align(status_bar_, LV_ALIGN_TOP_MID, 0, 0);        // Overlap with top_bar_

    notification_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(notification_label_, LV_HOR_RES);
    lv_obj_set_style_text_align(notification_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_label_set_text(notification_label_, "");
    lv_obj_align(notification_label_, LV_ALIGN_CENTER, 0, 0);
    lv_obj_add_flag(notification_label_, LV_OBJ_FLAG_HIDDEN);

    status_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(status_label_, LV_HOR_RES);
    lv_label_set_long_mode(status_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_label_set_text(status_label_, "Hala • @whereishassan");
    lv_obj_align(status_label_, LV_ALIGN_CENTER, 0, 0);

    /* Content */
    content_ = lv_obj_create(container_);
    lv_obj_set_scrollbar_mode(content_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_radius(content_, 0, 0);
    lv_obj_set_style_pad_all(content_, 0, 0);
    lv_obj_set_style_pad_row(content_, 0, 0);
    lv_obj_set_style_border_width(content_, 0, 0);
    lv_obj_set_width(content_, LV_HOR_RES);
    lv_obj_set_flex_grow(content_, 1);
    lv_obj_set_flex_flow(content_, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_flex_main_place(content_, LV_FLEX_ALIGN_CENTER, 0);
    lv_obj_set_style_flex_cross_place(content_, LV_FLEX_ALIGN_CENTER, 0);

    content_left_ = lv_obj_create(content_);
    lv_obj_set_size(content_left_, 42, 34);
    lv_obj_set_style_pad_all(content_left_, 0, 0);
    lv_obj_set_style_border_width(content_left_, 0, 0);
    lv_obj_set_scrollbar_mode(content_left_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(content_left_, LV_LAYOUT_NONE, 0);

    // Keep emotion_label_ hidden as fallback for SetEmotion(), while showing our animated face.
    emotion_label_ = lv_label_create(content_left_);
    lv_obj_set_style_text_font(emotion_label_, large_icon_font, 0);
    lv_label_set_text(emotion_label_, MATERIAL_SYMBOLS_ROBOT_2);
    lv_obj_add_flag(emotion_label_, LV_OBJ_FLAG_HIDDEN);

    CreateAnimatedFace_128x64();

    content_right_ = lv_obj_create(content_);
    lv_obj_set_size(content_right_, LV_SIZE_CONTENT, LV_PCT(100));
    lv_obj_set_style_pad_all(content_right_, 0, 0);
    lv_obj_set_style_border_width(content_right_, 0, 0);
    lv_obj_set_scrollbar_mode(content_right_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(content_right_, LV_OBJ_FLAG_SCROLLABLE);  // scrolled by animation
    lv_obj_set_flex_grow(content_right_, 1);
    lv_obj_add_flag(content_right_, LV_OBJ_FLAG_HIDDEN);

    // Multi-line, word-wrapped reply text that fills the area below the status bar.
    // Overflowing text is scrolled vertically by StartChatMessageScroll().
    chat_message_label_ = lv_label_create(content_right_);
    lv_label_set_text(chat_message_label_, "");
    lv_label_set_long_mode(chat_message_label_, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_align(chat_message_label_, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_set_width(chat_message_label_, LV_PCT(100));
    lv_obj_set_height(chat_message_label_, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(chat_message_label_, 2, 0);
    lv_obj_set_style_pad_top(chat_message_label_, 0, 0);
    lv_obj_set_style_text_line_space(chat_message_label_, 0, 0);
    low_battery_popup_ = lv_obj_create(screen);
    lv_obj_set_scrollbar_mode(low_battery_popup_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_size(low_battery_popup_, LV_HOR_RES * 0.9, text_font->line_height * 2);
    lv_obj_align(low_battery_popup_, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_color(low_battery_popup_, lv_color_black(), 0);
    lv_obj_set_style_radius(low_battery_popup_, 10, 0);
    low_battery_label_ = lv_label_create(low_battery_popup_);
    lv_label_set_text(low_battery_label_, Lang::Strings::BATTERY_NEED_CHARGE);
    lv_obj_set_style_text_color(low_battery_label_, lv_color_white(), 0);
    lv_obj_center(low_battery_label_);
    lv_obj_add_flag(low_battery_popup_, LV_OBJ_FLAG_HIDDEN);

    CreateBootSplash_128x64();
}

void OledDisplay::CreateBootSplash_128x64() {
    auto screen = lv_screen_active();
    boot_overlay_ = lv_obj_create(screen);
    lv_obj_set_size(boot_overlay_, LV_HOR_RES, LV_VER_RES);
    lv_obj_set_pos(boot_overlay_, 0, 0);
    lv_obj_set_style_radius(boot_overlay_, 0, 0);
    lv_obj_set_style_border_width(boot_overlay_, 1, 0);
    lv_obj_set_style_border_color(boot_overlay_, lv_color_black(), 0);
    lv_obj_set_style_bg_color(boot_overlay_, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(boot_overlay_, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(boot_overlay_, 0, 0);
    lv_obj_set_scrollbar_mode(boot_overlay_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(boot_overlay_, LV_LAYOUT_NONE, 0);

    // Decorative constellation dots around the splash
    static constexpr int32_t kDotPos[6][2] = {
        {10, 8}, {114, 8}, {6, 32}, {118, 32}, {14, 54}, {110, 54},
    };
    for (int i = 0; i < 6; i++) {
        boot_dots_[i] = lv_obj_create(boot_overlay_);
        lv_obj_set_size(boot_dots_[i], 3, 3);
        lv_obj_set_pos(boot_dots_[i], kDotPos[i][0], kDotPos[i][1]);
        lv_obj_set_style_radius(boot_dots_[i], LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(boot_dots_[i], lv_color_black(), 0);
        lv_obj_set_style_border_width(boot_dots_[i], 0, 0);
        lv_obj_add_flag(boot_dots_[i], LV_OBJ_FLAG_HIDDEN);
    }

    // Happy Hala ^ ^ eyes centered at top
    auto make_boot_eye = [&](int32_t x) {
        lv_obj_t* eye = lv_obj_create(boot_overlay_);
        lv_obj_set_size(eye, 18, 12);
        lv_obj_set_pos(eye, x, 14);
        lv_obj_set_style_radius(eye, 8, 0);
        lv_obj_set_style_bg_opa(eye, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_color(eye, lv_color_black(), 0);
        lv_obj_set_style_border_width(eye, 3, 0);
        lv_obj_set_style_border_side(
            eye,
            static_cast<lv_border_side_t>(LV_BORDER_SIDE_TOP | LV_BORDER_SIDE_LEFT | LV_BORDER_SIDE_RIGHT),
            0);
        return eye;
    };
    boot_eye_l_ = make_boot_eye(39);
    boot_eye_r_ = make_boot_eye(71);

    boot_title_ = lv_label_create(boot_overlay_);
    lv_label_set_text(boot_title_, "Hala");
    lv_obj_set_width(boot_title_, 110);
    lv_obj_set_style_text_align(boot_title_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_align(boot_title_, LV_ALIGN_CENTER, 0, 14);

    boot_tick_ = 0;
    boot_timer_ = lv_timer_create(
        [](lv_timer_t* timer) {
            auto* self = static_cast<OledDisplay*>(lv_timer_get_user_data(timer));
            self->UpdateBootSplash();
        },
        150, this);
}

void OledDisplay::UpdateBootSplash() {
    if (boot_overlay_ == nullptr) {
        return;
    }
    boot_tick_++;

    // Stage 1 (0..12 = 0..1.8s): "Hala" + happy eyes + twinkling dots
    // Stage 2 (13..24 = 1.95..3.6s): "dev by @whereishassan" centered
    // Stage 3 (25+): transition to main page
    for (int i = 0; i < 6; i++) {
        if (boot_dots_[i] == nullptr) continue;
        bool visible = ((boot_tick_ + i) % 3) != 0;
        if (visible) {
            lv_obj_remove_flag(boot_dots_[i], LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(boot_dots_[i], LV_OBJ_FLAG_HIDDEN);
        }
    }

    if (boot_tick_ == 12) {
        if (boot_eye_l_ != nullptr) lv_obj_add_flag(boot_eye_l_, LV_OBJ_FLAG_HIDDEN);
        if (boot_eye_r_ != nullptr) lv_obj_add_flag(boot_eye_r_, LV_OBJ_FLAG_HIDDEN);
        if (boot_title_ != nullptr) {
            lv_label_set_text(boot_title_, "dev by\n@whereishassan");
            lv_obj_align(boot_title_, LV_ALIGN_CENTER, 0, 0);
        }
    } else if (boot_tick_ >= 24) {
        if (boot_timer_ != nullptr) {
            lv_timer_delete(boot_timer_);
            boot_timer_ = nullptr;
        }
        lv_obj_del(boot_overlay_);
        boot_overlay_ = nullptr;
        boot_title_ = nullptr;
        boot_eye_l_ = nullptr;
        boot_eye_r_ = nullptr;
        for (int i = 0; i < 6; i++) boot_dots_[i] = nullptr;
    }
}

void OledDisplay::CreateAnimatedFace_128x64() {
    if (content_left_ == nullptr) {
        return;
    }

    auto make_eye = [&](int32_t x) {
        lv_obj_t* eye = lv_obj_create(content_left_);
        lv_obj_set_size(eye, 15, 18);
        lv_obj_set_pos(eye, x, 10);
        lv_obj_set_style_radius(eye, 5, 0);
        lv_obj_set_style_bg_color(eye, lv_color_black(), 0);
        lv_obj_set_style_border_color(eye, lv_color_black(), 0);
        lv_obj_set_style_border_width(eye, 0, 0);
        lv_obj_set_style_pad_all(eye, 0, 0);
        lv_obj_set_scrollbar_mode(eye, LV_SCROLLBAR_MODE_OFF);
        lv_obj_set_style_layout(eye, LV_LAYOUT_NONE, 0);
        return eye;
    };

    auto make_pupil = [](lv_obj_t* parent) {
        lv_obj_t* p = lv_obj_create(parent);
        lv_obj_set_size(p, 4, 4);
        lv_obj_set_pos(p, 3, 3);
        lv_obj_set_style_radius(p, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(p, lv_color_white(), 0);
        lv_obj_set_style_border_width(p, 0, 0);
        return p;
    };

    face_eye_left_ = make_eye(3);
    face_eye_right_ = make_eye(23);
    face_pupil_left_ = make_pupil(face_eye_left_);
    face_pupil_right_ = make_pupil(face_eye_right_);

    // Small thinking indicator dot at top-right
    face_think_dot_ = lv_obj_create(content_left_);
    lv_obj_set_size(face_think_dot_, 4, 4);
    lv_obj_set_pos(face_think_dot_, 36, 2);
    lv_obj_set_style_radius(face_think_dot_, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(face_think_dot_, lv_color_black(), 0);
    lv_obj_set_style_border_width(face_think_dot_, 0, 0);
    lv_obj_add_flag(face_think_dot_, LV_OBJ_FLAG_HIDDEN);

    // 5-bar mini audio waveform under eyes (visible when listening / speaking)
    for (int i = 0; i < 5; i++) {
        face_wave_bars_[i] = lv_obj_create(content_left_);
        lv_obj_set_size(face_wave_bars_[i], 3, 4);
        lv_obj_set_pos(face_wave_bars_[i], 8 + i * 5, 36);
        lv_obj_set_style_radius(face_wave_bars_[i], 1, 0);
        lv_obj_set_style_bg_color(face_wave_bars_[i], lv_color_black(), 0);
        lv_obj_set_style_border_width(face_wave_bars_[i], 0, 0);
        lv_obj_add_flag(face_wave_bars_[i], LV_OBJ_FLAG_HIDDEN);
    }

    // Centered idle brand label shown below the eyes when no chat text is on screen
    face_brand_label_ = lv_label_create(content_);
    lv_label_set_text(face_brand_label_, "Hala • @whereishassan");
    lv_obj_set_style_text_align(face_brand_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_width(face_brand_label_, LV_HOR_RES);
    lv_label_set_long_mode(face_brand_label_, LV_LABEL_LONG_CLIP);

    face_timer_ = lv_timer_create(
        [](lv_timer_t* timer) {
            auto* self = static_cast<OledDisplay*>(lv_timer_get_user_data(timer));
            self->UpdateFaceAnimation();
        },
        200, this);
}

void OledDisplay::UpdateFaceAnimation() {
    if (face_eye_left_ == nullptr || face_eye_right_ == nullptr ||
        face_pupil_left_ == nullptr || face_pupil_right_ == nullptr) {
        return;
    }

    face_tick_++;
    bool blink = (face_tick_ % 19) == 0;

    // Decide active visual style (state overrides emotion during active listening/speaking/connecting)
    enum class Style { kNeutral, kHappy, kListening, kThinking, kSpeaking, kSurprised };
    Style style = Style::kNeutral;
    if (face_state_ == FaceState::kListening) {
        style = Style::kListening;
    } else if (face_state_ == FaceState::kSpeaking) {
        style = Style::kSpeaking;
    } else if (face_state_ == FaceState::kConnecting) {
        style = Style::kThinking;
    } else {
        switch (face_emotion_) {
            case FaceEmotion::kHappy: style = Style::kHappy; break;
            case FaceEmotion::kSurprised: style = Style::kSurprised; break;
            case FaceEmotion::kThinking: style = Style::kThinking; break;
            default: style = Style::kNeutral; break;
        }
    }

    // Subtle vertical bounce when speaking
    int32_t eye_y = (style == Style::kSpeaking && (face_tick_ % 2 == 0)) ? 9 : 10;

    // Reset thinking dot & wave bars visibility
    if (face_think_dot_ != nullptr) {
        if (style == Style::kThinking && (face_tick_ % 3 != 0)) {
            lv_obj_remove_flag(face_think_dot_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_set_pos(face_think_dot_, 35, (face_tick_ % 2 == 0) ? 2 : 4);
        } else {
            lv_obj_add_flag(face_think_dot_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    bool show_wave = (style == Style::kSpeaking || style == Style::kListening);
    for (int i = 0; i < 5; i++) {
        if (face_wave_bars_[i] == nullptr) continue;
        if (show_wave) {
            static constexpr int32_t kHeights[] = {3, 7, 10, 6, 4, 9, 5, 8};
            int32_t h = kHeights[(face_tick_ + i * 2) % 8];
            if (style == Style::kListening) {
                h = (h + 2) / 2;
            }
            lv_obj_set_size(face_wave_bars_[i], 3, h);
            lv_obj_set_pos(face_wave_bars_[i], 9 + i * 5, 42 - h);
            lv_obj_remove_flag(face_wave_bars_[i], LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(face_wave_bars_[i], LV_OBJ_FLAG_HIDDEN);
        }
    }

    bool style_changed = (last_face_style_ != static_cast<int>(style)) || (last_face_blink_ != blink);
    if (!style_changed && style != Style::kSpeaking && style != Style::kListening) {
        return;
    }
    last_face_style_ = static_cast<int>(style);
    last_face_blink_ = blink;

    auto style_eye = [&](lv_obj_t* eye, lv_obj_t* pupil, int32_t x, int32_t w, int32_t h,
                         int32_t radius, bool hollow, int32_t border_w, lv_border_side_t bside,
                         bool show_pupil, int32_t px, int32_t py, int32_t p_sz, bool pupil_dark) {
        lv_obj_set_size(eye, w, h);
        lv_obj_set_pos(eye, x, eye_y + (18 - h) / 2);
        if (style_changed) {
            lv_obj_set_style_radius(eye, radius, 0);
            lv_obj_set_style_bg_opa(eye, hollow ? LV_OPA_TRANSP : LV_OPA_COVER, 0);
            lv_obj_set_style_border_width(eye, border_w, 0);
            lv_obj_set_style_border_side(eye, bside, 0);
            lv_obj_set_style_bg_color(pupil, pupil_dark ? lv_color_black() : lv_color_white(), 0);
        }
        if (show_pupil) {
            lv_obj_set_size(pupil, p_sz, p_sz);
            lv_obj_set_pos(pupil, px, py);
            lv_obj_remove_flag(pupil, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(pupil, LV_OBJ_FLAG_HIDDEN);
        }
    };

    if (blink && style != Style::kHappy) {
        style_eye(face_eye_left_, face_pupil_left_, 3, 15, 3, 1, false, 0, LV_BORDER_SIDE_FULL, false, 0, 0, 4, false);
        style_eye(face_eye_right_, face_pupil_right_, 23, 15, 3, 1, false, 0, LV_BORDER_SIDE_FULL, false, 0, 0, 4, false);
        return;
    }

    switch (style) {
        case Style::kHappy: {
            // Curved ^  ^ happy eyes (hollow top+sides arch)
            int32_t b = (face_tick_ % 8 < 4) ? 0 : -1;
            eye_y += b;
            style_eye(face_eye_left_, face_pupil_left_, 3, 15, 11, 7, true, 3,
                      static_cast<lv_border_side_t>(LV_BORDER_SIDE_TOP | LV_BORDER_SIDE_LEFT | LV_BORDER_SIDE_RIGHT),
                      false, 0, 0, 4, false);
            style_eye(face_eye_right_, face_pupil_right_, 23, 15, 11, 7, true, 3,
                      static_cast<lv_border_side_t>(LV_BORDER_SIDE_TOP | LV_BORDER_SIDE_LEFT | LV_BORDER_SIDE_RIGHT),
                      false, 0, 0, 4, false);
            break;
        }
        case Style::kListening: {
            // Circular ring eyes with pulsing inner core
            int32_t p = (face_tick_ % 4 < 2) ? 6 : 4;
            int32_t off = (15 - p) / 2 - 2;
            style_eye(face_eye_left_, face_pupil_left_, 3, 16, 16, LV_RADIUS_CIRCLE, true, 2, LV_BORDER_SIDE_FULL, true, off, off, p, true);
            style_eye(face_eye_right_, face_pupil_right_, 23, 16, 16, LV_RADIUS_CIRCLE, true, 2, LV_BORDER_SIDE_FULL, true, off, off, p, true);
            break;
        }
        case Style::kThinking: {
            // Round eyes looking upward-right
            int32_t px = (face_tick_ % 10 < 5) ? 7 : 6;
            style_eye(face_eye_left_, face_pupil_left_, 3, 15, 16, LV_RADIUS_CIRCLE, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            style_eye(face_eye_right_, face_pupil_right_, 23, 15, 16, LV_RADIUS_CIRCLE, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            break;
        }
        case Style::kSurprised: {
            // Wide ring eyes with centered pupil dot
            style_eye(face_eye_left_, face_pupil_left_, 3, 16, 16, LV_RADIUS_CIRCLE, true, 3, LV_BORDER_SIDE_FULL, true, 4, 4, 4, true);
            style_eye(face_eye_right_, face_pupil_right_, 23, 16, 16, LV_RADIUS_CIRCLE, true, 3, LV_BORDER_SIDE_FULL, true, 4, 4, 4, true);
            break;
        }
        case Style::kSpeaking: {
            int32_t px = (face_tick_ % 8 < 4) ? 3 : 8;
            style_eye(face_eye_left_, face_pupil_left_, 3, 15, 17, 5, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            style_eye(face_eye_right_, face_pupil_right_, 23, 15, 17, 5, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            break;
        }
        default: {
            // Neutral: rounded eyes with subtle glance
            uint32_t phase = (face_tick_ / 12) % 5;
            int32_t px = (phase == 1) ? 2 : (phase == 3 ? 8 : 3);
            style_eye(face_eye_left_, face_pupil_left_, 3, 15, 18, 5, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            style_eye(face_eye_right_, face_pupil_right_, 23, 15, 18, 5, false, 0, LV_BORDER_SIDE_FULL, true, px, 3, 4, false);
            break;
        }
    }
}

void OledDisplay::SetupUI_128x32() {
    DisplayLockGuard lock(this);

    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    auto text_font = lvgl_theme->text_font()->font();
    auto icon_font = lvgl_theme->icon_font()->font();
    auto large_icon_font = lvgl_theme->large_icon_font()->font();

    auto screen = lv_screen_active();
    lv_obj_set_style_text_font(screen, text_font, 0);

    /* Container */
    container_ = lv_obj_create(screen);
    lv_obj_set_size(container_, LV_HOR_RES, LV_VER_RES);
    lv_obj_set_flex_flow(container_, LV_FLEX_FLOW_ROW);
    lv_obj_set_style_pad_all(container_, 0, 0);
    lv_obj_set_style_border_width(container_, 0, 0);
    lv_obj_set_style_pad_column(container_, 0, 0);

    /* Emotion label on the left side */
    content_ = lv_obj_create(container_);
    lv_obj_set_size(content_, 32, 32);
    lv_obj_set_style_pad_all(content_, 0, 0);
    lv_obj_set_style_border_width(content_, 0, 0);
    lv_obj_set_style_radius(content_, 0, 0);

    emotion_label_ = lv_label_create(content_);
    lv_obj_set_style_text_font(emotion_label_, large_icon_font, 0);
    lv_label_set_text(emotion_label_, MATERIAL_SYMBOLS_ROBOT_2);
    lv_obj_center(emotion_label_);

    /* Right side */
    side_bar_ = lv_obj_create(container_);
    lv_obj_set_size(side_bar_, width_ - 32, 32);
    lv_obj_set_flex_flow(side_bar_, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_all(side_bar_, 0, 0);
    lv_obj_set_style_border_width(side_bar_, 0, 0);
    lv_obj_set_style_radius(side_bar_, 0, 0);
    lv_obj_set_style_pad_row(side_bar_, 0, 0);

    /* Status bar */
    status_bar_ = lv_obj_create(side_bar_);
    lv_obj_set_size(status_bar_, width_ - 32, 16);
    lv_obj_set_style_radius(status_bar_, 0, 0);
    lv_obj_set_flex_flow(status_bar_, LV_FLEX_FLOW_ROW);
    lv_obj_set_style_pad_all(status_bar_, 0, 0);
    lv_obj_set_style_border_width(status_bar_, 0, 0);
    lv_obj_set_style_pad_column(status_bar_, 0, 0);

    status_label_ = lv_label_create(status_bar_);
    lv_obj_set_flex_grow(status_label_, 1);
    lv_obj_set_style_pad_left(status_label_, 2, 0);
    lv_label_set_text(status_label_, Lang::Strings::INITIALIZING);

    notification_label_ = lv_label_create(status_bar_);
    lv_obj_set_flex_grow(notification_label_, 1);
    lv_obj_set_style_pad_left(notification_label_, 2, 0);
    lv_label_set_text(notification_label_, "");
    lv_obj_add_flag(notification_label_, LV_OBJ_FLAG_HIDDEN);

    mute_label_ = lv_label_create(status_bar_);
    lv_label_set_text(mute_label_, "");
    lv_obj_set_style_text_font(mute_label_, icon_font, 0);

    network_label_ = lv_label_create(status_bar_);
    lv_label_set_text(network_label_, "");
    lv_obj_set_style_text_font(network_label_, icon_font, 0);

    battery_label_ = lv_label_create(status_bar_);
    lv_label_set_text(battery_label_, "");
    lv_obj_set_style_text_font(battery_label_, icon_font, 0);

    chat_message_label_ = lv_label_create(side_bar_);
    lv_obj_set_size(chat_message_label_, width_ - 32, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_left(chat_message_label_, 2, 0);
    lv_label_set_long_mode(chat_message_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_label_set_text(chat_message_label_, "");

    // Start scrolling subtitle after a delay
    static lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_delay(&a, 1000);
    lv_anim_set_repeat_count(&a, LV_ANIM_REPEAT_INFINITE);
    lv_obj_set_style_anim(chat_message_label_, &a, LV_PART_MAIN);
    lv_obj_set_style_anim_duration(chat_message_label_, lv_anim_speed_clamped(60, 300, 60000),
                                   LV_PART_MAIN);
}

bool OledDisplay::SetEmotion(const char* emotion) {
    if (emotion != nullptr) {
        if (strcmp(emotion, "happy") == 0 || strcmp(emotion, "laughing") == 0 ||
            strcmp(emotion, "loving") == 0 || strcmp(emotion, "cool") == 0) {
            face_emotion_ = FaceEmotion::kHappy;
        } else if (strcmp(emotion, "surprised") == 0 || strcmp(emotion, "shocked") == 0) {
            face_emotion_ = FaceEmotion::kSurprised;
        } else if (strcmp(emotion, "thinking") == 0 || strcmp(emotion, "confused") == 0) {
            face_emotion_ = FaceEmotion::kThinking;
        } else {
            face_emotion_ = FaceEmotion::kNeutral;
        }
    }
    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    const char* utf8 = noto_emoji_get_utf8(emotion);
    const lv_font_t* emotion_font = lvgl_theme->emoji_font()->font();
    if (utf8 == nullptr) {
        utf8 = material_symbols_get_utf8(emotion);
        emotion_font = lvgl_theme->large_icon_font()->font();
    }
    DisplayLockGuard lock(this);
    if (emotion_label_ == nullptr) {
        return false;
    }
    if (utf8 != nullptr) {
        lv_obj_set_style_text_font(emotion_label_, emotion_font, 0);
        lv_label_set_text(emotion_label_, utf8);
        return true;
    }
    // Neither font has a glyph for this name, so what is shown is the neutral placeholder and
    // not the emotion that was asked for.
    lv_obj_set_style_text_font(emotion_label_, lvgl_theme->emoji_font()->font(), 0);
    lv_label_set_text(emotion_label_, NOTO_EMOJI_NEUTRAL);
    return false;
}

void OledDisplay::SetTheme(Theme* theme) {
    DisplayLockGuard lock(this);

    auto lvgl_theme = static_cast<LvglTheme*>(theme);
    auto text_font = lvgl_theme->text_font()->font();

    auto screen = lv_screen_active();
    lv_obj_set_style_text_font(screen, text_font, 0);
}

void OledDisplay::SetPowerSaveMode(bool on) {
    if (panel_) {
        // NVS key names are limited to 15 characters (NVS_KEY_NAME_MAX_SIZE
        // includes the null terminator), so keep the key on a constant that
        // refuses to compile if it ever outgrows the limit.
        static constexpr char kPowerSaveDisplayOffKey[] = "ps_display_off";
        static_assert(sizeof(kPowerSaveDisplayOffKey) <= NVS_KEY_NAME_MAX_SIZE,
                      "NVS key name must fit in 15 characters");
        Settings settings("wifi", false);
        if (settings.GetBool(kPowerSaveDisplayOffKey, false)) {
            esp_lcd_panel_disp_on_off(panel_, !on);
        }
    }
    LvglDisplay::SetPowerSaveMode(on);
}
