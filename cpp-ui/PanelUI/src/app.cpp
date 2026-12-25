// ============================================================================
//  app.cpp — 无边框窗口 + D3D11 + Dear ImGui 主循环
// ============================================================================
#include "app.h"

#include <d3d11.h>
#include <dxgi1_2.h>
#include <dwmapi.h>
#include <windowsx.h>
#include <cmath>

#include "imgui_impl_dx11.h"
#include "imgui_impl_win32.h"

#include <cstdio>
#include <string>

#pragma comment(lib, "d3d11.lib")
#pragma comment(lib, "dxgi.lib")
#pragma comment(lib, "dwmapi.lib")
#pragma comment(lib, "dcomp.lib")

extern IMGUI_IMPL_API LRESULT ImGui_ImplWin32_WndProcHandler(HWND hWnd, UINT msg, WPARAM wParam,
                                                             LPARAM lParam);

namespace panel {

namespace {

App* g_app = nullptr;

const ImGuiWindowFlags kRootFlags =
    ImGuiWindowFlags_NoTitleBar | ImGuiWindowFlags_NoResize | ImGuiWindowFlags_NoMove |
    ImGuiWindowFlags_NoScrollbar | ImGuiWindowFlags_NoScrollWithMouse |
    ImGuiWindowFlags_NoCollapse | ImGuiWindowFlags_NoSavedSettings |
    ImGuiWindowFlags_NoBringToFrontOnFocus | ImGuiWindowFlags_NoNavFocus |
    ImGuiWindowFlags_NoBackground;

std::wstring PlacementPath()
{
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    std::wstring dir = (n > 0) ? std::wstring(buf, n) : std::wstring(L".");
    dir += L"\\PanelUI";
    CreateDirectoryW(dir.c_str(), nullptr);
    return dir + L"\\window.ini";
}

std::wstring SettingsPath()
{
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    std::wstring dir = (n > 0) ? std::wstring(buf, n) : std::wstring(L".");
    dir += L"\\PanelUI";
    CreateDirectoryW(dir.c_str(), nullptr);
    return dir + L"\\settings.ini";
}

LRESULT WINAPI WndProc(HWND hWnd, UINT msg, WPARAM wParam, LPARAM lParam)
{
    static bool sizing = false;
    if (ImGui_ImplWin32_WndProcHandler(hWnd, msg, wParam, lParam))
        return 1;

    switch (msg)
    {
    case WM_NCCALCSIZE:
        // Region, hit testing and rendering all use the same client origin.
        return 0;
    case WM_NCHITTEST:
    {
        POINT p = { GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam) };
        ScreenToClient(hWnd, &p);

        return g_app ? g_app->HitTest(p) : HTCLIENT;
    }

    case WM_ENTERSIZEMOVE:
        sizing = true;
        return 0;
    case WM_EXITSIZEMOVE:
        sizing = false;
        return 0;
    case WM_SIZE:
        // 系统拖动循环会暂停 Run()，在这里绘制当前客户区。
        if (sizing && wParam != SIZE_MINIMIZED && g_app) g_app->RenderFrame();
        return 0;

    case WM_SYSCOMMAND:
        if ((wParam & 0xFFF0) == SC_KEYMENU) return 0;   // 屏蔽 Alt 菜单
        break;

    case WM_DPICHANGED:
    {
        if (g_app) g_app->SetDpi(LOWORD(wParam));
        RECT* r = (RECT*)lParam;
        SetWindowPos(hWnd, nullptr, r->left, r->top, r->right - r->left, r->bottom - r->top,
                     SWP_NOZORDER | SWP_NOACTIVATE);
        return 0;
    }

    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hWnd, msg, wParam, lParam);
}

} // namespace

// ---------------------------------------------------------------------------
bool App::Init(HINSTANCE instance)
{
    instance_ = instance;
    g_app = this;

    ImGui_ImplWin32_EnableDpiAwareness();

    // 读取上次窗口位置和设置
    LoadWindowPlacement();
    LoadSettings();

    WNDCLASSEXW wc = {};
    wc.cbSize        = sizeof(wc);
    wc.style         = CS_CLASSDC;
    wc.lpfnWndProc   = WndProc;
    wc.hInstance     = instance;
    wc.hCursor       = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));
    wc.hbrBackground = nullptr;
    wc.lpszClassName = L"PanelUIWindow";
    wc.hIcon         = LoadIconW(instance, MAKEINTRESOURCEW(101));
    wc.hIconSm       = wc.hIcon;
    if (!RegisterClassExW(&wc)) return false;

    // 初始尺寸按 CSS 设计稿 1010x700，再乘 DPI
    HMONITOR primary = MonitorFromPoint(POINT{0, 0}, MONITOR_DEFAULTTOPRIMARY);
    dpi_ = ImGui_ImplWin32_GetDpiScaleForMonitor(primary);
    int w = (int)(kDesignWidth * dpi_);
    int h = (int)(kDesignHeight * dpi_);

    RECT wa;
    SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0);
    int x = wa.left + ((wa.right - wa.left) - w) / 2;
    int y = wa.top + ((wa.bottom - wa.top) - h) / 2;

    if (rememberPos_)
    {
        if (savedW_ > 200 && savedH_ > 200) { w = savedW_; h = savedH_; }
        x = savedX_;
        y = savedY_;
    }

    hwnd_ = CreateWindowExW(WS_EX_APPWINDOW | WS_EX_NOREDIRECTIONBITMAP, L"PanelUIWindow", L"Panel UI",
                            WS_POPUP | WS_THICKFRAME | WS_CLIPCHILDREN, x, y, w, h,
                            nullptr, nullptr, instance, nullptr);
    if (!hwnd_) return false;

    DWMNCRENDERINGPOLICY ncPolicy = DWMNCRP_DISABLED;
    DwmSetWindowAttribute(hwnd_, DWMWA_NCRENDERING_POLICY, &ncPolicy, sizeof(ncPolicy));

    dpi_ = ImGui_ImplWin32_GetDpiScaleForHwnd(hwnd_);

    if (!CreateDevice()) return false;
    hasWindowBlur_ = windowBlur_.Init(hwnd_);

    // ---- ImGui ----
    IMGUI_CHECKVERSION();
    ImGui::CreateContext();
    ImGuiIO& io = ImGui::GetIO();
    io.IniFilename = nullptr;
    io.LogFilename = nullptr;
    io.ConfigFlags |= ImGuiConfigFlags_NavEnableKeyboard;

    ImGui::StyleColorsDark();
    ImGuiStyle& style = ImGui::GetStyle();
    style.WindowRounding   = 0.0f;
    style.WindowBorderSize = 0.0f;
    style.WindowPadding    = ImVec2(0, 0);
    style.AntiAliasedLines = true;
    style.AntiAliasedFill  = true;

    if (!fonts_.Load()) return false;

    ImGui_ImplWin32_Init(hwnd_);
    ImGui_ImplDX11_Init(device_, context_);

    if (!backdrop_.Init(device_, context_)) return false;

    startTime_ = ImGui::GetTime();
    state_.Init(startTime_);
    theme_ = MakeNightTheme();

    // 跟随系统主题时先取一次
    themePoll_ = 100;
    PollSystemTheme();
    ready_ = true;
    RenderFrame();
    if (FAILED(renderError_)) return false;
    ShowWindow(hwnd_, SW_SHOW);
    return true;
}

LRESULT App::HitTest(POINT p) const
{
    if (shape_.Tilted())
    {
        const ImVec2 point = shape_.Map(ImVec2(float(p.x), float(p.y)), true);
        p = {LONG(lroundf(point.x)), LONG(lroundf(point.y))};
    }
    const RoundedBounds& panel = shape_.panel;
    if (p.x < panel.left || p.x >= panel.right || p.y < panel.top || p.y >= panel.bottom)
        return HTCLIENT;
    const int border = (int)std::ceil(7.0f * dpi_);
    const int corner = (int)std::ceil(panel.diameter * 0.5f) + border;
    const int left = p.x - panel.left, right = panel.right - 1 - p.x;
    const int top = p.y - panel.top, bottom = panel.bottom - 1 - p.y;
    if ((left < border || top < border) && left < corner && top < corner) return HTTOPLEFT;
    if ((right < border || top < border) && right < corner && top < corner) return HTTOPRIGHT;
    if ((left < border || bottom < border) && left < corner && bottom < corner) return HTBOTTOMLEFT;
    if ((right < border || bottom < border) && right < corner && bottom < corner) return HTBOTTOMRIGHT;
    if (left < border) return HTLEFT;
    if (right < border) return HTRIGHT;
    if (top < border) return HTTOP;
    if (bottom < border) return HTBOTTOM;
    return p.y < headerBottom_ ? HTCAPTION : HTCLIENT;
}

bool App::ApplyWindowShape(const WindowShape& shape)
{
    if (shape == shape_) return true;
    HRGN region = CreateRectRgn(0, 0, 0, 0);
    if (!region) return false;
    auto add = [region](const RoundedBounds& b) {
        if (b.left >= b.right || b.top >= b.bottom) return true;
        HRGN part = CreateRoundRectRgn(b.left, b.top, b.right + 1, b.bottom + 1,
                                       b.diameter, b.diameter);
        if (!part) return false;
        bool ok = CombineRgn(region, region, part, RGN_OR) != ERROR;
        DeleteObject(part);
        return ok;
    };
    bool ok = true;
    if (shape.Tilted())
    {
        // Sample the four rounded corners in panel space, then project the outline.
        const auto& b = shape.panel;
        const float r = fminf(b.diameter * 0.5f, 0.5f * fminf(float(b.right-b.left), float(b.bottom-b.top)));
        const ImVec2 centers[] = {{b.right-r, b.top+r}, {b.right-r, b.bottom-r},
                                  {b.left+r, b.bottom-r}, {b.left+r, b.top+r}};
        constexpr int steps = 12;
        POINT points[4 * (steps + 1)];
        int count = 0;
        for (int corner = 0; corner < 4; ++corner)
            for (int i = 0; i <= steps; ++i)
            {
                const float angle = (corner - 1 + float(i) / steps) * 1.57079633f;
                const ImVec2 point = shape.Map({centers[corner].x + r*cosf(angle), centers[corner].y + r*sinf(angle)});
                points[count++] = {LONG(lroundf(point.x)), LONG(lroundf(point.y))};
            }
        HRGN part = CreatePolygonRgn(points, count, WINDING);
        ok = part && CombineRgn(region, region, part, RGN_OR) != ERROR;
        if (part) DeleteObject(part);
    }
    else ok = add(shape.panel);
    if (ok) ok = add(shape.rail);
    for (const auto& hint : shape.hints)
        if (ok) ok = add(hint);
    // On success, Windows owns the region and excludes its holes from mouse input.
    if (!ok || !SetWindowRgn(hwnd_, region, FALSE))
    {
        DeleteObject(region);
        return false;
    }
    shape_ = shape;
    return true;
}

// ---------------------------------------------------------------------------
bool App::CreateDevice()
{
    using Microsoft::WRL::ComPtr;
    D3D_FEATURE_LEVEL levels[] = { D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_10_0 };
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
#ifdef _DEBUG
    flags |= D3D11_CREATE_DEVICE_DEBUG;
#endif
    auto create = [&](UINT deviceFlags) {
        return D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, deviceFlags, levels,
                                 _countof(levels), D3D11_SDK_VERSION, &device_, nullptr, &context_);
    };
    HRESULT hr = create(flags);
    if (hr == DXGI_ERROR_SDK_COMPONENT_MISSING) hr = create(D3D11_CREATE_DEVICE_BGRA_SUPPORT);
    if (FAILED(hr)) return false;

    ComPtr<IDXGIDevice> dxgi;
    ComPtr<IDXGIAdapter> adapter;
    ComPtr<IDXGIFactory2> factory;
    if (FAILED(device_->QueryInterface(IID_PPV_ARGS(&dxgi))) ||
        FAILED(dxgi->GetAdapter(&adapter)) ||
        FAILED(adapter->GetParent(IID_PPV_ARGS(&factory)))) return false;

    RECT client{};
    GetClientRect(hwnd_, &client);
    DXGI_SWAP_CHAIN_DESC1 sd{};
    sd.Width = client.right;
    sd.Height = client.bottom;
    sd.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    sd.SampleDesc.Count = 1;
    sd.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    sd.BufferCount = 2;
    sd.Scaling = DXGI_SCALING_STRETCH;
    sd.SwapEffect = DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL;
    sd.AlphaMode = DXGI_ALPHA_MODE_PREMULTIPLIED;
    ComPtr<IDXGISwapChain1> chain;
    if (FAILED(factory->CreateSwapChainForComposition(device_, &sd, nullptr, &chain)) ||
        FAILED(DCompositionCreateDevice(dxgi.Get(), IID_PPV_ARGS(&composition_))) ||
        FAILED(composition_->CreateTargetForHwnd(hwnd_, TRUE, &target_)) ||
        FAILED(composition_->CreateVisual(&visual_)) ||
        FAILED(visual_->SetContent(chain.Get())) ||
        FAILED(target_->SetRoot(visual_.Get())) ||
        FAILED(composition_->Commit())) return false;
    swap_ = chain.Detach();
    return SUCCEEDED(CreateRenderTarget());
}

HRESULT App::CreateRenderTarget()
{
    ID3D11Texture2D* back = nullptr;
    HRESULT hr = swap_->GetBuffer(0, IID_PPV_ARGS(&back));
    if (FAILED(hr)) return hr;
    D3D11_TEXTURE2D_DESC desc;
    back->GetDesc(&desc);
    hr = device_->CreateRenderTargetView(back, nullptr, &rtv_);
    back->Release();
    if (SUCCEEDED(hr)) { bufferWidth_ = desc.Width; bufferHeight_ = desc.Height; }
    return hr;
}

HRESULT App::ResizeRenderTarget(UINT width, UINT height)
{
    if (rtv_ && width == bufferWidth_ && height == bufferHeight_) return S_OK;
    context_->OMSetRenderTargets(0, nullptr, nullptr);
    DestroyRenderTarget();
    HRESULT hr = swap_->ResizeBuffers(0, width, height, DXGI_FORMAT_UNKNOWN, 0);
    return FAILED(hr) ? hr : CreateRenderTarget();
}

void App::DestroyRenderTarget()
{
    themeReveal_.Cancel();
    if (rtv_) { rtv_->Release(); rtv_ = nullptr; }
}

void App::DestroyDevice()
{
    DestroyRenderTarget();
    visual_.Reset();
    target_.Reset();
    composition_.Reset();
    if (swap_)    { swap_->Release();    swap_ = nullptr; }
    if (context_) { context_->Release(); context_ = nullptr; }
    if (device_)  { device_->Release();  device_ = nullptr; }
}

// ---------------------------------------------------------------------------
void App::PollSystemTheme()
{
    if (themeReveal_.RemainingSeconds() > 0.0f) return;
    if (!state_.rows[S_GENERAL][G_SYSTEM_THEME].b) return;
    if (--themePoll_ > 0) return;
    themePoll_ = 60;

    DWORD light = 1;
    DWORD size  = sizeof(light);
    HKEY key = nullptr;
    if (RegOpenKeyExW(HKEY_CURRENT_USER,
                      L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize", 0,
                      KEY_READ, &key) == ERROR_SUCCESS)
    {
        RegQueryValueExW(key, L"AppsUseLightTheme", nullptr, nullptr, (LPBYTE)&light, &size);
        RegCloseKey(key);
    }
    state_.night = (light == 0);
}

void App::LoadWindowPlacement()
{
    std::wstring path = PlacementPath();
    wchar_t buf[64] = {};

    GetPrivateProfileStringW(L"window", L"x", L"", buf, 64, path.c_str());
    if (buf[0]) savedX_ = _wtoi(buf);
    GetPrivateProfileStringW(L"window", L"y", L"", buf, 64, path.c_str());
    if (buf[0]) savedY_ = _wtoi(buf);
    GetPrivateProfileStringW(L"window", L"w", L"", buf, 64, path.c_str());
    if (buf[0]) savedW_ = _wtoi(buf);
    GetPrivateProfileStringW(L"window", L"h", L"", buf, 64, path.c_str());
    if (buf[0]) savedH_ = _wtoi(buf);
    GetPrivateProfileStringW(L"window", L"valid", L"0", buf, 64, path.c_str());
    rememberPos_ = (buf[0] == L'1');
}

void App::SaveWindowPlacement()
{
    if (!hwnd_) return;
    if (!state_.rows[S_GENERAL][G_REMEMBER_POSITION].b) return;

    RECT rc;
    if (!GetWindowRect(hwnd_, &rc)) return;

    std::wstring path = PlacementPath();
    wchar_t buf[64];
    swprintf_s(buf, L"%ld", rc.left);   WritePrivateProfileStringW(L"window", L"x", buf, path.c_str());
    swprintf_s(buf, L"%ld", rc.top);    WritePrivateProfileStringW(L"window", L"y", buf, path.c_str());
    swprintf_s(buf, L"%ld", rc.right - rc.left);  WritePrivateProfileStringW(L"window", L"w", buf, path.c_str());
    swprintf_s(buf, L"%ld", rc.bottom - rc.top);  WritePrivateProfileStringW(L"window", L"h", buf, path.c_str());
    WritePrivateProfileStringW(L"window", L"valid", L"1", path.c_str());
}

// ---------------------------------------------------------------------------
void App::RenderFrame()
{
    if (!ready_ || rendering_ || quit_) return;
    ImGuiIO& io = ImGui::GetIO();
    ImGui_ImplWin32_NewFrame();
    const int w = (int)io.DisplaySize.x;
    const int h = (int)io.DisplaySize.y;
    if (w <= 0 || h <= 0) return;

    rendering_ = true;
    renderError_ = ResizeRenderTarget(w, h);
    if (FAILED(renderError_))
    {
        quit_ = true;
        rendering_ = false;
        return;
    }
    ImGui_ImplDX11_NewFrame();
    ImGui::NewFrame();

    if (state_.night != theme_.night)
        theme_ = state_.night ? MakeNightTheme() : MakeLightTheme();

    // ---- 壁纸 + 背板模糊 ----
    const bool animate = state_.rows[S_MOTION][0].b && !state_.reduceMotion;
    const float radius = blurTransition_.Sample(state_.blurRadius, ImGui::GetTime(), animate);
    // The host backdrop itself softens detail. Fade it in over the first 10 pixels.
    const float low = fminf(1.0f, fmaxf(0.0f, radius / 10.0f));
    const float blurMix = state_.rows[S_GENERAL][G_BLUR].b ? low * low * (3.0f - 2.0f * low) : 0.0f;
    if (blurMix > 0)
    {
        backdrop_.Resize(w, h);
        backdrop_.Render(hasWindowBlur_ ? 0.0f : radius, state_.rows[S_LOOK][1].b ? 1.25f : 1.0f);
    }

    // ---- 界面 ----
    ImGui::SetNextWindowPos(ImVec2(0, 0));
    ImGui::SetNextWindowSize(io.DisplaySize);
    ImGui::PushStyleVar(ImGuiStyleVar_WindowPadding, ImVec2(0, 0));
    ImGui::PushStyleVar(ImGuiStyleVar_WindowBorderSize, 0.0f);
    ImGui::Begin("##root", nullptr, kRootFlags);

    FrameCtx fc;
    fc.dl        = ImGui::GetWindowDrawList();
    fc.theme     = theme_;
    fc.fonts     = fonts_;
    fc.st        = &state_;
    fc.snow      = &snow_;
    fc.screen    = io.DisplaySize;
    fc.dt        = io.DeltaTime;
    fc.now       = ImGui::GetTime();
    themeReveal_.Advance(fc.now, state_.rows[S_MOTION][0].b && !state_.reduceMotion);
    fc.themeSwitchSeconds = themeReveal_.RemainingSeconds();
    fc.canTilt = state_.rows[S_GENERAL][G_TILT].b && !state_.reduceMotion &&
                 state_.rows[S_GENERAL][G_TILT_STRENGTH].f > 0 && panelTilt_.Prepare(device_, w, h);
    fc.blurTex   = blurMix > 0 ? backdrop_.Blurred() : 0;
    fc.blurMix   = blurMix;
    fc.noiseTex  = state_.rows[S_LOOK][3].b ? backdrop_.Noise() : 0;
    fc.hoverLight = backdrop_.HoverLight();
    POINT cursor;
    if (GetCursorPos(&cursor) && ScreenToClient(hwnd_, &cursor))
        fc.proximityCursor = ImVec2((float)cursor.x, (float)cursor.y);

    if (DrawFrame(fc)) quit_ = true;
    if (fc.railMoved) themeReveal_.Cancel();

    windowBlur_.Update(fc.shape, radius, blurMix * fc.panelVisibility);
    headerBottom_ = fc.headerBottom;

    ImGui::End();
    ImGui::PopStyleVar(2);

    // ---- 提交 ----
    ImDrawList* panelList = ImGui::GetBackgroundDrawList();
    ImGui::Render();

    if (rtv_)
    {
        ID3D11RenderTargetView* uiTarget = themeReveal_.FrameTarget(rtv_);
        context_->OMSetRenderTargets(1, &uiTarget, nullptr);
        const float clear[4] = {};
        // The tilt pass replaces every destination pixel, including transparent pixels.
        if (!fc.shape.Tilted()) context_->ClearRenderTargetView(uiTarget, clear);
        panelTilt_.Render(context_, uiTarget, ImGui::GetDrawData(), panelList, fc.shape);
        themeReveal_.Composite(context_, rtv_);
        if (fc.themeSwitchRequested)
        {
            if (animate)
                themeReveal_.Start(device_, context_, rtv_, fc, state_.rows[S_MOTION][4].f * 0.001f);
            state_.night = !theme_.night;
        }
    }

    renderError_ = ApplyWindowShape(fc.shape) ? swap_->Present(1, 0) : E_FAIL;
    swapOccluded_ = (renderError_ == DXGI_STATUS_OCCLUDED);
    if (FAILED(renderError_)) quit_ = true;
    rendering_ = false;
}

int App::Run()
{
    while (!quit_)
    {
        MSG msg;
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE))
        {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
            if (msg.message == WM_QUIT) quit_ = true;
        }
        if (quit_) break;

        // 最小化时不渲染，避免 0 尺寸后备缓冲
        if (IsIconic(hwnd_))
        {
            MsgWaitForMultipleObjectsEx(0, nullptr, INFINITE, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
            continue;
        }

        // 被遮挡时降频等待，重新可见后恢复
        if (swapOccluded_)
        {
            renderError_ = swap_->Present(0, DXGI_PRESENT_TEST);
            if (FAILED(renderError_)) break;
            if (renderError_ == DXGI_STATUS_OCCLUDED)
            {
                MsgWaitForMultipleObjectsEx(0, nullptr, 50, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
                continue;
            }
            swapOccluded_ = false;
        }

        RenderFrame();

        // 每秒检查一次系统主题
        PollSystemTheme();

        // 定期保存设置（防止被任务管理器结束时丢失）
        static double lastSave = 0;
        double now = ImGui::GetTime();
        if (now - lastSave > 2.0)
        {
            SaveSettings();
            lastSave = now;
        }
    }
    if (FAILED(renderError_))
    {
        wchar_t message[96];
        swprintf_s(message, L"无法更新窗口画面 (Direct3D 0x%08X)。", (UINT)renderError_);
        MessageBoxW(hwnd_, message, L"Panel UI", MB_OK | MB_ICONERROR);
        return 1;
    }
    return 0;
}


// ---------------------------------------------------------------------------
void App::LoadSettings()
{
    std::wstring path = SettingsPath();
    wchar_t buf[64] = {};

    // night theme
    GetPrivateProfileStringW(L"state", L"night", L"1", buf, 64, path.c_str());
    state_.night = (buf[0] == L'1');

    // section
    GetPrivateProfileStringW(L"state", L"section", L"0", buf, 64, path.c_str());
    state_.section = _wtoi(buf);

    // rows
    for (int si = 0; si < kSectionCount; ++si)
    {
        for (int ri = 0; ri < kSections[si].RowCount(); ++ri)
        {
            wchar_t key[32];
            swprintf_s(key, L"r%d_%d_b", si, ri);
            GetPrivateProfileStringW(L"rows", key, L"", buf, 64, path.c_str());
            if (buf[0]) state_.rows[si][ri].b = (buf[0] == L'1');

            swprintf_s(key, L"r%d_%d_f", si, ri);
            GetPrivateProfileStringW(L"rows", key, L"", buf, 64, path.c_str());
            if (buf[0]) state_.rows[si][ri].f = (float)_wtof(buf);

            // sync ref values
            const RowDef& d = kSections[si].rows[ri];
            if (d.ref != Ref::None)
            {
                if (d.kind == RowKind::Toggle) state_.SetRefBool(d.ref, state_.rows[si][ri].b);
                else                           state_.SetRefFloat(d.ref, state_.rows[si][ri].f);
            }
            state_.rows[si][ri].knob = state_.rows[si][ri].b ? 1.0f : 0.0f;
            state_.rows[si][ri].slider = {state_.rows[si][ri].f, state_.rows[si][ri].f};
        }
    }
}

void App::SaveSettings()
{
    std::wstring path = SettingsPath();
    wchar_t buf[64];

    WritePrivateProfileStringW(L"state", L"night", state_.night ? L"1" : L"0", path.c_str());
    swprintf_s(buf, L"%d", state_.section);
    WritePrivateProfileStringW(L"state", L"section", buf, path.c_str());

    for (int si = 0; si < kSectionCount; ++si)
    {
        for (int ri = 0; ri < kSections[si].RowCount(); ++ri)
        {
            wchar_t key[32];
            swprintf_s(key, L"r%d_%d_b", si, ri);
            WritePrivateProfileStringW(L"rows", key, state_.rows[si][ri].b ? L"1" : L"0", path.c_str());

            swprintf_s(key, L"r%d_%d_f", si, ri);
            swprintf_s(buf, L"%.4f", state_.rows[si][ri].f);
            WritePrivateProfileStringW(L"rows", key, buf, path.c_str());
        }
    }
}

void App::Shutdown()
{
    ready_ = false;
    SaveWindowPlacement();
    SaveSettings();

    ImGui_ImplDX11_Shutdown();
    ImGui_ImplWin32_Shutdown();
    ImGui::DestroyContext();

    backdrop_.Shutdown();
    DestroyDevice();

    if (hwnd_) DestroyWindow(hwnd_);
    UnregisterClassW(L"PanelUIWindow", instance_);
    g_app = nullptr;
}

} // namespace panel
