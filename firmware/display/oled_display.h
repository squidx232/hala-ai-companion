#ifndef OLED_DISPLAY_H
#define OLED_DISPLAY_H

#include "lvgl_display.h"

#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>

#include <string>

class OledDisplay : public LvglDisplay {
private:
    esp_lcd_panel_io_handle_t panel_io_ = nullptr;
    esp_lcd_panel_handle_t panel_ = nullptr;

    lv_obj_t* top_bar_ = nullptr;
    lv_obj_t* status_bar_ = nullptr;
    lv_obj_t* content_ = nullptr;
    lv_obj_t* content_left_ = nullptr;
    lv_obj_t* content_right_ = nullptr;
    lv_obj_t* container_ = nullptr;
    lv_obj_t* side_bar_ = nullptr;
    lv_obj_t* emotion_label_ = nullptr;
    lv_obj_t* chat_message_label_ = nullptr;

    // Animated Hala eyes for 128x64 OLED
    enum class FaceState {
        kIdle,
        kConnecting,
        kListening,
        kSpeaking,
    };
    enum class FaceEmotion {
        kNeutral,
        kHappy,
        kSurprised,
        kThinking,
    };
    lv_obj_t* face_eye_left_ = nullptr;
    lv_obj_t* face_eye_right_ = nullptr;
    lv_obj_t* face_pupil_left_ = nullptr;
    lv_obj_t* face_pupil_right_ = nullptr;
    lv_obj_t* face_think_dot_ = nullptr;
    lv_obj_t* face_wave_bars_[5] = {nullptr};
    lv_obj_t* face_brand_label_ = nullptr;
    lv_obj_t* boot_overlay_ = nullptr;
    lv_obj_t* boot_dots_[6] = {nullptr};
    lv_obj_t* boot_title_ = nullptr;
    lv_obj_t* boot_eye_l_ = nullptr;
    lv_obj_t* boot_eye_r_ = nullptr;
    lv_timer_t* boot_timer_ = nullptr;
    uint32_t boot_tick_ = 0;
    lv_timer_t* face_timer_ = nullptr;
    FaceState face_state_ = FaceState::kIdle;
    FaceEmotion face_emotion_ = FaceEmotion::kNeutral;
    uint32_t face_tick_ = 0;
    int last_face_style_ = -1;
    bool last_face_blink_ = false;

    // Text-only reply support (no speaker): keep the last assistant reply on screen
    // for a while after the conversation tries to clear it.
    static constexpr uint32_t kAssistantMessageHoldMs = 10000;
    lv_timer_t* chat_clear_timer_ = nullptr;
    bool assistant_message_shown_ = false;

    virtual bool Lock(int timeout_ms = 0) override;
    virtual void Unlock() override;

    void SetupUI_128x64();
    void SetupUI_128x32();
    void CreateAnimatedFace_128x64();
    void CreateBootSplash_128x64();
    void UpdateBootSplash();
    void UpdateFaceAnimation();
    void ApplyChatMessage(const std::string& content);
    void ClearChatMessageNow();
    void CancelPendingChatClear();
    void StartChatMessageScroll();

public:
    OledDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
                int height, bool mirror_x, bool mirror_y);
    ~OledDisplay();

    virtual void SetupUI() override;
    virtual void SetStatus(const char* status) override;
    virtual void SetChatMessage(const char* role, const char* content) override;
    virtual void RemoveChatMessage(const char* role, const char* content) override;
    virtual bool SetEmotion(const char* emotion) override;
    virtual void SetTheme(Theme* theme) override;
    virtual bool IsMonochrome() const override { return true; }
    void SetPowerSaveMode(bool on) override;
};

#endif  // OLED_DISPLAY_H
