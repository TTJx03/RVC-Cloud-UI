// ============================================================================
//  app.h — 窗口 / D3D11 / 主循环
// ============================================================================
#pragma once

#include <windows.h>
#include <string>
#include <d3d11.h>
#include <dcomp.h>
#include <wrl/client.h>

#include "imgui.h"
#include "theme.h"
#include "fonts.h"
#include "state.h"
#include "snow.h"
#include "backdrop.h"
#include "windowblur.h"
#include "themereveal.h"
#include "panel.h"
#include "paneltilt.h"
#include "bridge.h"

namespace panel {

class App
{
public:
    bool Init(HINSTANCE instance);
    int  Run();
    void Shutdown();

    // 供 WndProc 使用
    void  SetDpi(UINT dpi) { if (dpi) dpi_ = static_cast<float>(dpi) / 96.0f; }
    void  RenderFrame();
    LRESULT HitTest(POINT clientPoint) const;

private:
    bool CreateDevice();
    void DestroyDevice();
    HRESULT CreateRenderTarget();
    HRESULT ResizeRenderTarget(UINT width, UINT height);
    void DestroyRenderTarget();
    bool ApplyWindowShape(const WindowShape& shape);
    void LoadWindowPlacement();
    void SaveWindowPlacement();
    void LoadSettings();
    void SaveSettings();
    std::string SettingsSnapshot();
    void PollSystemTheme();

    HINSTANCE    instance_ = nullptr;
    HWND         hwnd_     = nullptr;
    ID3D11Device*        device_  = nullptr;
    ID3D11DeviceContext* context_ = nullptr;
    IDXGISwapChain*      swap_    = nullptr;
    Microsoft::WRL::ComPtr<IDCompositionDevice> composition_;
    Microsoft::WRL::ComPtr<IDCompositionTarget> target_;
    Microsoft::WRL::ComPtr<IDCompositionVisual> visual_;
    ID3D11RenderTargetView* rtv_  = nullptr;
    ID3D11ShaderResourceView* avatarSrv_ = nullptr;
    UINT bufferWidth_ = 0, bufferHeight_ = 0;
    HRESULT renderError_ = S_OK;
    bool rendering_ = false;
    bool  swapOccluded_ = false;
    float dpi_ = 1.0f;

    UiState   state_;
    Fonts     fonts_;
    Snow      snow_;
    Backdrop  backdrop_;
    WindowBlur windowBlur_;
    ThemeReveal themeReveal_;
    BridgeClient bridge_;
    SliderTransition blurTransition_{kDefaultBlurRadius, kDefaultBlurRadius};
    PanelTilt panelTilt_;
    bool hasWindowBlur_ = false;
    Theme     theme_;

    WindowShape shape_;
    float headerBottom_ = 0.0f;

    int   themePoll_ = 0;
    bool  settingsReady_ = false;
    std::string lastSettingsSnapshot_;
    bool  ready_ = false;
    bool  quit_ = false;
    double startTime_ = 0.0;

    // 窗口位置记忆
    bool rememberPos_ = false;
    int  savedX_ = 0, savedY_ = 0, savedW_ = 0, savedH_ = 0;
};

} // namespace panel
