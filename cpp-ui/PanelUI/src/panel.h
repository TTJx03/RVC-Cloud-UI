// ============================================================================
//  panel.h — 界面绘制入口
// ============================================================================
#pragma once

#include "imgui.h"
#include "theme.h"
#include "fonts.h"
#include "state.h"
#include "snow.h"
#include "bridge.h"
#include <array>
#include <cfloat>
#include <string>

namespace panel {

inline constexpr float kDesignWidth = 1010.0f;
inline constexpr float kDesignHeight = 700.0f;

struct RoundedBounds
{
    int left = 0, top = 0, right = 0, bottom = 0, diameter = 0;
    bool operator==(const RoundedBounds&) const = default;
};

// Centered coordinates, with positive depth pointing away from the viewer.
// The symmetric 2x2 numerator foreshortens only the direction of rotation.
struct PanelProjection
{
    float xx = 1, xy = 0, yy = 1;
    float depthX = 0, depthY = 0;
    bool operator==(const PanelProjection&) const = default;

    ImVec2 Forward(ImVec2 p) const
    {
        const float w = 1 + depthX*p.x + depthY*p.y;
        return {(xx*p.x + xy*p.y)/w, (xy*p.x + yy*p.y)/w};
    }

    ImVec2 Inverse(ImVec2 p) const
    {
        const float x = yy*p.x - xy*p.y, y = xx*p.y - xy*p.x;
        const float w = xx*yy - xy*xy - depthX*x - depthY*y;
        return {x/w, y/w};
    }
};

struct WindowShape
{
    RoundedBounds panel, rail;
    PanelProjection projection;
    bool Tilted() const { return projection.depthX != 0 || projection.depthY != 0; }
    ImVec2 Center() const { return ImVec2((panel.left + panel.right) * 0.5f, (panel.top + panel.bottom) * 0.5f); }
    ImVec2 Map(ImVec2 point, bool inverse = false) const
    {
        if (!Tilted()) return point;
        const ImVec2 center = Center();
        const ImVec2 local(point.x - center.x, point.y - center.y);
        const ImVec2 mapped = inverse ? projection.Inverse(local) : projection.Forward(local);
        return ImVec2(center.x + mapped.x, center.y + mapped.y);
    }
    std::array<RoundedBounds, kRailButtonCount> hints{};
    bool operator==(const WindowShape&) const = default;
};

struct FrameCtx
{
    ImDrawList* dl        = nullptr;
    Theme       theme;
    Fonts       fonts;
    UiState*    st        = nullptr;
    Snow*       snow      = nullptr;
    ImVec2      screen    = ImVec2(0, 0);
    float       dt        = 0.0f;
    double      now       = 0.0;
    ImTextureID blurTex   = 0;
    float blurMix = 1.0f;
    ImTextureID noiseTex  = 0;
    ImTextureID hoverLight = 0;
    ImTextureID avatarTex = 0;

    ImVec2 proximityCursor = ImVec2(-FLT_MAX, -FLT_MAX);
    bool canTilt = false;
    ImVec2 themeOrigin{};
    float themeSwitchSeconds = 0.0f;
    bool themeSwitchRequested = false;
    bool minimizeRequested = false;
    bool railMoved = false;

    bool RequestThemeSwitch()
    {
        if (themeSwitchSeconds > 0.0f || themeSwitchRequested) return false;
        themeSwitchRequested = true;
        return true;
    }
    WindowShape shape;
    float headerBottom = 0.0f;
    float panelVisibility = 0.0f;

    // Python 核心桥接状态与命令通道（见 bridge.h）
    BridgeSnapshot core;
    BridgeClient*  bridge = nullptr;
};

// 绘制一帧界面；返回 true 表示请求退出
bool DrawFrame(FrameCtx& ctx);

} // namespace panel
