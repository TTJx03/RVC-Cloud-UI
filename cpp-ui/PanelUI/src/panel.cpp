#include <algorithm>
#include "panel.h"
#include "draw2d.h"
#include "widgets.h"
#include "icons.h"
#include "sections.h"

#include <cmath>
#include <map>
#include <cstdio>
#include <ctime>
#ifdef _WIN32
#include <windows.h>
#include <shellapi.h>
#endif

namespace panel {

namespace {

using namespace panel::d2d;

struct RailMetrics
{
    float thickness, button, gap, endPadding, groupGap, panelGap;

    float Length(int items, int separators) const
    {
        return 2 * endPadding + items * button +
               (items - 1) * gap + separators * groupGap;
    }
};
constexpr RailMetrics kVerticalRail{40, 30, 4, 7, 8, 18};
constexpr RailMetrics kHorizontalRail{34, 26, 3, 7, 8, 10};

RoundedBounds PixelBounds(ImVec2 mn, ImVec2 mx, float radius)
{
    return { (int)lroundf(mn.x), (int)lroundf(mn.y), (int)lroundf(mx.x),
             (int)lroundf(mx.y), (int)lroundf(radius * 2.0f) };
}

struct UI
{
    FrameCtx*    c  = nullptr;
    ImDrawList*  dl = nullptr;
    const Theme* th = nullptr;
    const Fonts* fn = nullptr;
    UiState*     st = nullptr;

    float  s  = 1.0f;    // 设计像素到客户区像素的比例，含界面缩放
    float  ga = 1.0f;    // 全局入场透明度
    ImVec2 scr;

    ImVec2 pMin, pMax;   // 面板
    ImVec2 rMin, rMax;   // 图标栏
    float  radius   = 22.0f;
    float  padX     = 30.0f;
    float  headH    = 0.0f;
    float  footH    = 0.0f;
    float  bodyTop  = 0.0f;
    float  bodyBot  = 0.0f;
    float  bodyH    = 0.0f;
    float  rowH     = 48.0f;
    bool   railHoriz = false;
    RailEdge dock = RailEdge::Left;

    ImVec2 railBtnMin[kRailButtonCount];
    ImVec2 railBtnMax[kRailButtonCount];
    const char* railLabels[kRailButtonCount] = {};
    int    railItemCount = 0;
    int    hoverRail    = -1;

    bool requestQuit = false;

    ImU32 A(ImU32 col, float k = 1.0f) const { return Fade(col, ga * k); }

    void Run();
    void Layout();
    void UpdateTilt();
    void UpdateHoverLight();
    void PaintHoverLight(ImVec2 mn, ImVec2 mx, float rounding, float reach, float opacity);
    void DrawGlass(ImVec2 mn, ImVec2 mx, float rounding);
    void DrawPanel();
    void DrawRail();
    void DrawHead();
    void DrawBody();
    void DrawRvcBody();
    void DrawParamsBody();
    void DrawCloudBody();
    void DrawHomeBody();
    void DrawLocalBody(bool bridge);
    void DrawFoot();
    void DrawRipples();
    void DrawTooltip();
    void HandleKeys();
    void SelectSection(int idx);
    void Row(int si, int ri, float top);
};

// ------------------------------------------------------------------ 图标栏条目
// 图标栏分四种形态：主层 / 云端 / 本地 / UI 个性化。常驻区
// （UI 个性化、主题、移动、关闭）在所有形态底部显示。
struct RailItem
{
    IconId      icon;
    const char* label;
    int         section;    // >=0 点击进该页
    int         action;     // 0 页面 1 进云端 2 进本地 3 进UI 4 返回
                            // 5 主题 6 移动 7 关闭
    bool        separatorBefore;
};

int BuildRailItems(RailMode mode, RailItem* out)
{
    int n = 0;
    auto add = [&](IconId icon, const char* label, int section,
                   int action, bool sep) {
        out[n++] = { icon, label, section, action, sep };
    };
    if (mode == RailMode::Main)
    {
        add(IconId::General, "主页", S_HOME, 0, false);
        add(IconId::Mic, "云端变声", S_RVC, 1, true);
        add(IconId::Phone, "本地手机变声", S_BRIDGE, 2, false);
    }
    else
    {
        add(IconId::Back, "返回", -1, 4, false);
        if (mode == RailMode::Cloud)
        {
            add(IconId::Mic, "主控台", S_RVC, 0, true);
            add(IconId::Sliders, "变声参数", S_PARAMS, 0, false);
            add(IconId::Cloud, "云端部署", S_CLOUD, 0, false);
        }
        else if (mode == RailMode::Local)
        {
            add(IconId::Bridge, "桥接模式", S_BRIDGE, 0, true);
        }
        else
        {
            const int uiSections[] = { S_GENERAL, S_LOOK, S_MOTION,
                S_LAYOUT, S_TYPE, S_DATA };
            for (int i = 0; i < 6; ++i)
                add(kSections[uiSections[i]].icon,
                    kSections[uiSections[i]].label,
                    uiSections[i], 0, i == 0);
        }
    }
    // 常驻区
    add(IconId::Palette, "UI 个性化设置", S_GENERAL, 3, true);
    add(IconId::Sun, "切换主题", -1, 5, false);
    add(IconId::ArrowsHorizontal, "移动图标栏", -1, 6, false);
    add(IconId::About, "最小化", -1, 8, false);
    add(IconId::About, "关闭", -1, 7, false);
    return n;
}

float RailTargetLength(RailMode mode, const RailMetrics& metrics)
{
    RailItem items[kRailButtonCount];
    const int n = BuildRailItems(mode, items);
    int seps = 0;
    for (int i = 0; i < n; ++i) if (items[i].separatorBefore) ++seps;
    return metrics.Length(n, seps);
}

// ------------------------------------------------------------------ 布局
void UI::Layout()
{
    scr = c->screen;
    railHoriz = st->rows[S_LAYOUT][2].b;
    dock = railHoriz ? st->horizontalEdge : st->verticalEdge;
    if (dock != st->previousEdge)
    {
        for (auto& hint : st->railHints) hint = {};
        for (float& hover : st->railHover) hover = 0;
        for (auto& ripple : st->ripples) ripple.used = false;
        st->hintCandidate = -1;
        st->previousEdge = dock;
        c->railMoved = true;
    }
    const float fit = fminf(scr.x / kDesignWidth, scr.y / kDesignHeight);
    const bool animate = st->rows[S_MOTION][0].b && !st->reduceMotion;
    st->displayedScale = animate ? Approach(st->displayedScale, st->uiScale, 34.0f, c->dt)
                                 : st->uiScale;
    if (fabsf(st->displayedScale - st->uiScale) < 0.01f) st->displayedScale = st->uiScale;
    const float zoom = st->displayedScale / 100.0f;
    s = fit * zoom;

    const float margin = 18.0f * fit;
    const RailMetrics& metrics = railHoriz ? kHorizontalRail : kVerticalRail;
    const float rail = metrics.thickness * s;
    const float gap = metrics.panelGap * s;
    const float targetLength = RailTargetLength(st->railMode, metrics);
    if (st->railLength <= 0.0f) st->railLength = targetLength;
    st->railLength = animate
        ? Approach(st->railLength, targetLength, 18.0f, c->dt)
        : targetLength;
    if (fabsf(st->railLength - targetLength) < 0.05f)
        st->railLength = targetLength;
    const float length = st->railLength * s;
    const float panelW = (scr.x - (kDesignWidth - 830.0f) * fit) * zoom;
    const float panelH = (scr.y - (kDesignHeight - 560.0f) * fit) * zoom;
    const float centerY = (scr.y + (dock == RailEdge::Top ? rail + gap :
                                   dock == RailEdge::Bottom ? -rail - gap : 0)) * 0.5f;
    // 四条边分别到达固定边界后停住，继续放大不会反向挤小面板。
    const float railLane = margin + rail + gap;
    pMin = ImVec2(fmaxf((scr.x - panelW) * 0.5f, dock == RailEdge::Left ? railLane : margin),
                  fmaxf(centerY - panelH * 0.5f, dock == RailEdge::Top ? railLane : margin));
    pMax = ImVec2(fminf((scr.x + panelW) * 0.5f, scr.x - (dock == RailEdge::Right ? railLane : margin)),
                  fminf(centerY + panelH * 0.5f, scr.y - (dock == RailEdge::Bottom ? railLane : margin)));

    if (!railHoriz)
    {
        const float left = dock == RailEdge::Left ? pMin.x - gap - rail : pMax.x + gap;
        const float top = (pMin.y + pMax.y - length) * 0.5f;
        rMin = ImVec2(left, top);
        rMax = ImVec2(left + rail, top + length);
    }
    else
    {
        const float top = dock == RailEdge::Top ? pMin.y - gap - rail : pMax.y + gap;
        const float left = (pMin.x + pMax.x - length) * 0.5f;
        rMin = ImVec2(left, top);
        rMax = ImVec2(left + length, top + rail);
    }

    radius = st->radius * s;
    padX   = st->rowPad * s;

    float eS   = 10.0f * s;
    float tS   = 24.0f * s;
    float subS = 12.0f * s;
    headH = 24.0f * s + eS * 1.34f + 7.0f * s + tS * 1.34f + 5.0f * s + subS * 1.34f + 18.0f * s;

    float fS = st->rows[S_DATA][3].f * s;
    footH = 12.0f * s + fS * 1.34f + 12.0f * s + 1.0f;

    bodyTop = pMin.y + headH;
    bodyBot = pMax.y - footH;
    bodyH   = bodyBot - bodyTop;

    // 入场：整体上浮 18px + 淡入
    float rise = 1.0f;
    if (animate)
    {
        float t = (float)(c->now - st->appStart) / 0.8f;
        rise = EaseRise(t);
    }
    ga = rise;

    float dy = (1.0f - rise) * 18.0f * s;
    if (dy > 0.01f)
    {
        pMin.y += dy; pMax.y += dy;
        rMin.y += dy; rMax.y += dy;
        bodyTop += dy; bodyBot += dy;
    }
}

void UI::UpdateTilt()
{
    auto& shape = c->shape;
    shape.panel = PixelBounds(pMin, pMax, radius);
    const float halfW = (shape.panel.right - shape.panel.left) * 0.5f;
    const float halfH = (shape.panel.bottom - shape.panel.top) * 0.5f;
    const bool enabled = c->canTilt && !st->reduceMotion && st->rows[S_GENERAL][G_TILT].b;
    const float strength = st->rows[S_GENERAL][G_TILT_STRENGTH].f * 0.01f;
    if (!enabled || strength <= 0 || halfW < 1 || halfH < 1)
    {
        st->tilt = {};
        return;
    }
    // Sense the stationary footprint so moving the visible border cannot retrigger the tilt.
    ImVec2 target{};
    const ImVec2 mouse = c->proximityCursor, center = shape.Center();
    if (ImGui::IsMousePosValid(&mouse))
    {
        const float dx = mouse.x - center.x, dy = mouse.y - center.y;
        const float distance = hypotf(dx, dy);
        if (distance > 0)
        {
            // Measure direction in screen pixels. The aspect ratio affects reach only.
            const float radial = Saturate(fmaxf(fabsf(dx)/halfW, fabsf(dy)/halfH));
            const float outside = hypotf(fmaxf(0, fabsf(dx)-halfW), fmaxf(0, fabsf(dy)-halfH));
            const float proximity = Saturate(1 - outside / fmaxf(1, 20*s));
            constexpr float maxAngle = 15.0f * 3.14159265f / 180.0f;
            const float angle = maxAngle * strength * proximity * radial*radial * (3 - 2*radial);
            target = {angle * dx/distance, angle * dy/distance};
        }
    }
    // Hold the plane while the captured outgoing theme is on screen.
    if (c->themeSwitchSeconds <= 0)
    {
        auto follow = [&](float value, float dest) {
            const float next = Approach(value, dest, 13.0f, c->dt);
            return fabsf(next - dest) < 0.00008f ? dest : next;
        };
        st->tilt.x = follow(st->tilt.x, target.x);
        st->tilt.y = follow(st->tilt.y, target.y);
    }
    const float angle = hypotf(st->tilt.x, st->tilt.y);
    if (angle <= 0) return;
    const float ux = st->tilt.x / angle, uy = st->tilt.y / angle;
    const float shorten = cosf(angle) - 1;
    const float depth = sinf(angle) / (3.0f * fmaxf(halfW, halfH));
    auto& plane = shape.projection;
    plane = {1 + shorten*ux*ux, shorten*ux*uy, 1 + shorten*uy*uy, depth*ux, depth*uy};

    // Only fit when a projected corner would cross the viewport or navigation rail.
    const float left = dock == RailEdge::Left ? rMax.x + 2*s : 0;
    const float right = dock == RailEdge::Right ? rMin.x - 2*s : scr.x;
    const float top = dock == RailEdge::Top ? rMax.y + 2*s : 0;
    const float bottom = dock == RailEdge::Bottom ? rMin.y - 2*s : scr.y;
    float fit = 1;
    for (float x : {-halfW, halfW})
        for (float y : {-halfH, halfH})
        {
            const ImVec2 p = plane.Forward({x, y});
            if (p.x < 0) fit = fminf(fit, (left - center.x)/p.x);
            if (p.x > 0) fit = fminf(fit, (right - center.x)/p.x);
            if (p.y < 0) fit = fminf(fit, (top - center.y)/p.y);
            if (p.y > 0) fit = fminf(fit, (bottom - center.y)/p.y);
        }
    plane.xx *= fit;
    plane.xy *= fit;
    plane.yy *= fit;
}

void UI::UpdateHoverLight()
{
    const ImVec2 mouse = ImGui::GetIO().MousePos;
    const bool over = ImGui::IsWindowHovered(ImGuiHoveredFlags_AllowWhenBlockedByActiveItem) &&
                      (ImGui::IsMouseHoveringRect(rMin, rMax) || ImGui::IsMouseHoveringRect(pMin, pMax));
    const bool animate = st->rows[S_MOTION][0].b && !st->reduceMotion;
    if (over)
    {
        if (!animate || st->lightAlpha < 0.01f) st->lightPos = mouse;
        else
        {
            st->lightPos.x = Approach(st->lightPos.x, mouse.x, 48.0f, c->dt);
            st->lightPos.y = Approach(st->lightPos.y, mouse.y, 48.0f, c->dt);
        }
    }
    const float target = over ? 1.0f : 0.0f;
    st->lightAlpha = animate ? Approach(st->lightAlpha, target, over ? 30.0f : 18.0f, c->dt) : target;
}

void UI::PaintHoverLight(ImVec2 mn, ImVec2 mx, float rounding, float reach, float opacity)
{
    if (!c->hoverLight || st->lightAlpha < 0.005f) return;
    const ImVec2 pos = dl == c->dl ? st->lightPos : c->shape.Map(st->lightPos, true);
    ImVec2 lo(pos.x - reach, pos.y - reach), hi(pos.x + reach, pos.y + reach);
    if (lo.x >= mx.x || lo.y >= mx.y || hi.x <= mn.x || hi.y <= mn.y) return;
    const float inv = 0.5f / reach;
    const ImVec2 uv0((mn.x - lo.x) * inv, (mn.y - lo.y) * inv);
    const ImVec2 uv1((mx.x - lo.x) * inv, (mx.y - lo.y) * inv);
    dl->PushClipRect(lo, hi, true);
    dl->AddImageRounded(c->hoverLight, mn, mx, uv0, uv1,
                        A(Rgba(240, 247, 255, opacity * st->lightAlpha)), rounding);
    dl->PopClipRect();
}

// ------------------------------------------------------------------ 面板
void UI::DrawGlass(ImVec2 mn, ImVec2 mx, float rounding)
{
    const bool textured = st->rows[S_GENERAL][G_BLUR].b && c->blurTex;
    const float opacity = Saturate(st->glassOpacity * 0.01f) * ga;
    const float tintAlpha = opacity * (1.0f - (textured ? c->blurMix * (1.0f - AlphaOf(th->glassTop)) : 0.0f));
    if (textured && opacity > tintAlpha)
    {
        // Source-over: tintAlpha + (1 - tintAlpha) * textureAlpha == opacity.
        const float textureAlpha = (opacity - tintAlpha) / (1.0f - tintAlpha);
        ImVec2 uv0(mn.x / scr.x, mn.y / scr.y);
        ImVec2 uv1(mx.x / scr.x, mx.y / scr.y);
        dl->AddImageRounded(c->blurTex, mn, mx, uv0, uv1,
                            WithAlpha(IM_COL32_WHITE, textureAlpha), rounding);
    }
    FillRoundRectVGradient(dl, mn, mx, rounding,
                           WithAlpha(th->glassTop, tintAlpha), WithAlpha(th->glassBot, tintAlpha));
}

void UI::DrawPanel()
{
    c->headerBottom = pMin.y + headH;
    c->panelVisibility = ga;
    DrawGlass(pMin, pMax, radius);

    // 细颗粒噪点
    if (st->rows[S_LOOK][3].b && c->noiseTex)
    {
        ImU32 col = th->night ? Rgba(255, 255, 255, 0.038f * ga) : Rgba(40, 46, 54, 0.03f * ga);
        dl->PushClipRect(pMin, pMax, true);
        dl->AddImageRounded(c->noiseTex, pMin, pMax, ImVec2(0, 0), ImVec2(1, 1), col, radius);
        dl->PopClipRect();
    }

    PaintHoverLight(pMin, pMax, radius, 78.0f * s, th->night ? 0.075f : 0.22f);
    // 描边
    StrokeRoundRect(dl, pMin, pMax, radius, A(th->glassLine), 1.0f);
    if (st->rows[S_LOOK][0].b)
        TopInnerHighlight(dl, pMin, pMax, radius, A(Rgba(255, 255, 255, 0.075f)));

    // 雪花
    if (st->snowOn && c->snow)
    {
        dl->PushClipRect(pMin, pMax, true);
        c->snow->Draw(dl, pMin, radius, Fade(th->snow, ga));
        dl->PopClipRect();
    }
}

// ------------------------------------------------------------------ 图标栏
void UI::DrawRail()
{
    float k  = s;
    const RailMetrics& metrics = railHoriz ? kHorizontalRail : kVerticalRail;
    const float rr = metrics.thickness * 0.5f * k;

    c->shape.rail = PixelBounds(rMin, rMax, rr);
    DrawGlass(rMin, rMax, rr);
    PaintHoverLight(rMin, rMax, rr, 44.0f * k, th->night ? 0.18f : 0.24f);
    StrokeRoundRect(dl, rMin, rMax, rr, A(th->railLine), 1.0f);

    const float btnS = metrics.button * k;
    auto onRail = [&](float along, float across) {
        return railHoriz ? ImVec2(rMin.x + along, (rMin.y+rMax.y)*0.5f + across)
                         : ImVec2((rMin.x+rMax.x)*0.5f + across, rMin.y + along);
    };

    RailItem items[kRailButtonCount];
    const int count = BuildRailItems(st->railMode, items);
    railItemCount = count;
    for (int i = 0; i < kRailButtonCount; ++i)
        railLabels[i] = i < count ? items[i].label : "";

    ImGuiIO& io = ImGui::GetIO();
    float dt = io.DeltaTime;
    const bool animateHover = st->rows[S_MOTION][0].b && !st->reduceMotion;
    const ImVec2 cursor = c->proximityCursor;
    const bool trackProximity = !railHoriz && ImGui::IsMousePosValid(&cursor);

    // 形态切换动画：条目逐个淡入上浮（与切页同一套动效设置）
    const float dur = fmaxf(0.08f, st->rows[S_MOTION][4].f * 0.001f);

    float along = metrics.endPadding + metrics.button * 0.5f;
    for (int i = 0; i < count; ++i)
    {
        const RailItem& item = items[i];
        if (item.separatorBefore)
        {
            const float sepAt = (along - metrics.button * 0.5f -
                                 metrics.gap * 0.5f +
                                 metrics.groupGap * 0.5f) * k;
            dl->AddLine(onRail(sepAt, -7*k), onRail(sepAt, 7*k),
                        A(th->hair), k);
            along += metrics.groupGap;
        }
        const bool isTheme = item.action == 5;
        const bool isSide = item.action == 6;
        const bool isClose = item.action == 7;
        const bool isMinimize = item.action == 8;
        const bool active =
            (item.action == 0 && item.section == st->section) ||
            (item.action == 3 && st->railMode == RailMode::Ui);
        const ImVec2 c0 = onRail(along * k, 0);
        along += metrics.button + metrics.gap;
        const ImVec2 mn(c0.x-btnS*0.5f, c0.y-btnS*0.5f);
        const ImVec2 mx(c0.x+btnS*0.5f, c0.y+btnS*0.5f);
        railBtnMin[i] = mn;
        railBtnMax[i] = mx;

        char id[24];
        snprintf(id, sizeof(id), "##rail%d", i);
        ImGui::SetCursorScreenPos(mn);
        ImGui::InvisibleButton(id, ImVec2(btnS, btnS));
        bool hovered = ImGui::IsItemHovered();
        bool clicked = ImGui::IsItemClicked(ImGuiMouseButton_Left);

        float& hv = st->railHover[i];
        if (isTheme) c->themeOrigin = clicked ? io.MousePos : c0;
        float light = railHoriz && hovered && !active ? 1.0f : 0.0f;
        if (trackProximity)
        {
            const float dx = cursor.x - c0.x, dy = cursor.y - c0.y;
            const float t = Saturate(1.0f - sqrtf(dx * dx + dy * dy) / (56.0f * k));
            light = t * t * (3.0f - 2.0f * t);
        }
        hv = animateHover ? Approach(hv, light, railHoriz ? 14.0f : (light > hv ? 11.0f : 9.0f), dt) : light;

        if (hovered)
        {
            hoverRail = i;
            if (!isTheme || c->themeSwitchSeconds <= 0.0f)
                ImGui::SetMouseCursor(ImGuiMouseCursor_Hand);
        }

        // 入场：逐个错开淡入（形态切换时）
        float enter = 1.0f;
        if (animateHover)
        {
            const float t = (float)((c->now - st->railModeT) -
                                    0.02f * i) / dur;
            enter = st->rows[S_MOTION][1].b ? EaseSpring(t)
                                            : EaseRise(t);
        }
        const float enterA = Saturate(enter);
        const float slide = (1.0f - enter) * 6.0f * k;
        const ImVec2 ec = railHoriz ? ImVec2(c0.x + slide, c0.y)
                                    : ImVec2(c0.x, c0.y + slide);

        // activePop 动画
        float scale = 1.0f;
        if (item.section >= 0 && st->railPop[item.section] > 0.0f)
        {
            float pp = 1.0f - st->railPop[item.section];
            if (pp < 0.6f) scale = 0.86f + 0.20f * EaseSpring(pp / 0.6f);
            else           scale = 1.06f - 0.06f * ((pp - 0.6f) / 0.4f);
            st->railPop[item.section] -= dt / 0.45f;
            if (st->railPop[item.section] < 0.0f)
                st->railPop[item.section] = 0.0f;
        }

        float bw = btnS * scale;
        float bh = btnS * scale;
        ImVec2 bmn(ec.x - bw * 0.5f, ec.y - bh * 0.5f);
        ImVec2 bmx(ec.x + bw * 0.5f, ec.y + bh * 0.5f);

        if (active)
            FillRoundRect(dl, bmn, bmx, 10.0f * k,
                          A(th->railActive, enterA));
        if (hv > 0.01f && (!active || !railHoriz))
            FillRoundRect(dl, bmn, bmx, 10.0f * k,
                          A(th->railHover,
                            hv * (active ? 0.55f : 1.0f) * enterA));

        if (active && !railHoriz)
        {
            const float bx = dock == RailEdge::Right ? rMax.x - 5.0f*k : rMin.x + 2.0f*k;
            ImVec2 b0(bx, ec.y - 8.0f * k);
            ImVec2 b1(bx + 3.0f * k, ec.y + 8.0f * k);
            SoftBlob(dl, ec, 14.0f * k,
                     A(Rgba(190, 205, 225, 0.30f), enterA), 8);
            FillRoundRectVGradient(dl, b0, b1, 2.0f * k,
                                   A(th->accentA, enterA),
                                   A(th->accentB, enterA));
        }
        else if (active && railHoriz)
        {
            const float y = dock == RailEdge::Bottom ? bmn.y + k : bmx.y - 3*k;
            FillRoundRect(dl, ImVec2(ec.x - 5*k, y),
                          ImVec2(ec.x + 5*k, y + 2*k), k,
                          A(th->accentA, enterA));
        }

        if (isMinimize)
        {
            if (hovered)
                FillRoundRect(dl, bmn, bmx, 10.0f * k,
                              A(th->railActive, enterA));
            const float r = 5.5f * k;
            dl->AddLine(ImVec2(ec.x - r, ec.y),
                        ImVec2(ec.x + r, ec.y),
                        A(th->railIcon, enterA), 1.5f * k);
        }
        else if (isClose)
        {
            if (hovered)
                FillRoundRect(dl, bmn, bmx, 10.0f * k,
                              A(Rgba(230, 90, 90, 0.18f), enterA));
            const float r = 5.5f * k;
            const ImU32 col = hovered
                ? A(Rgba(230, 90, 90, 1.0f), enterA)
                : A(th->railIcon, enterA);
            dl->AddLine(ImVec2(ec.x - r, ec.y - r),
                        ImVec2(ec.x + r, ec.y + r), col, 1.5f * k);
            dl->AddLine(ImVec2(ec.x + r, ec.y - r),
                        ImVec2(ec.x - r, ec.y + r), col, 1.5f * k);
        }
        else
        {
            const IconId icon = isTheme
                ? (th->night ? IconId::Sun : IconId::Moon)
                : isSide
                    ? (railHoriz ? IconId::ArrowsVertical
                                 : IconId::ArrowsHorizontal)
                    : item.icon;
            const bool locked =
                (item.action == 1 && c->core.bridgeRunning) ||
                (item.action == 2 && c->core.streaming) ||
                (item.section == S_DIRECT && c->core.bridgeRunning);
            ImU32 iconCol = active
                ? A(th->ink, enterA)
                : A(LerpColor(th->railIcon, th->ink, hv),
                    enterA * (locked ? 0.3f : 1.0f));
            DrawIcon(dl, icon, ec, 17.0f * k * scale, iconCol);
        }

        if (!clicked) continue;
        st->SpawnRipple(io.MousePos, mn, mx);
        auto enterMode = [&](RailMode mode, int section) {
            st->railMode = mode;
            st->railModeT = c->now;
            for (float& h : st->railHover) h = 0.0f;
            for (auto& hint : st->railHints) hint = {};
            st->hintCandidate = -1;
            if (section >= 0) SelectSection(section);
            if (c->bridge && mode == RailMode::Cloud)
                c->bridge->SendCommand("set_mode",
                                       "{\"mode\":\"cloud\"}");
            if (c->bridge && mode == RailMode::Local)
                c->bridge->SendCommand("set_mode",
                                       "{\"mode\":\"local\"}");
        };
        switch (item.action)
        {
        case 7: requestQuit = true; break;
        case 8: c->minimizeRequested = true; break;
        case 6:
            if (railHoriz)
                st->horizontalEdge = dock == RailEdge::Top
                    ? RailEdge::Bottom : RailEdge::Top;
            else
                st->verticalEdge = dock == RailEdge::Left
                    ? RailEdge::Right : RailEdge::Left;
            break;
        case 5: c->RequestThemeSwitch(); break;
        case 4: enterMode(RailMode::Main, S_HOME); break;
        case 1:
            if (!c->core.bridgeRunning)
                enterMode(RailMode::Cloud, S_RVC);
            break;
        case 2:
            if (!c->core.streaming)
                enterMode(RailMode::Local, S_BRIDGE);
            break;
        case 3:
            if (st->railMode != RailMode::Ui)
                enterMode(RailMode::Ui, S_GENERAL);
            break;
        default:
            if (!(item.section == S_DIRECT && c->core.bridgeRunning))
                SelectSection(item.section);
            break;
        }
    }
}

void UI::SelectSection(int idx)
{
    if (idx < 0 || idx >= kSectionCount) return;
    st->section  = idx;
    st->sectionT = c->now;
    st->railPop[idx] = 1.0f;
}

// ------------------------------------------------------------------ 头部
void UI::DrawHead()
{
    const SectionDef& sec = kSections[st->section];
    float left = pMin.x + padX;
    float y = pMin.y + 24.0f * s;

    // 小标题
    float eS = 10.0f * s;
    bool upper = st->rows[S_TYPE][1].b;
    const char* eyebrow = upper ? "PANEL" : "Panel";
    TextSpaced(dl, fn->ui, eS, ImVec2(left, y), A(th->ink3), eyebrow, 0.34f * eS);
    y += eS * 1.34f + 7.0f * s;

    // 标题
    float tS = 24.0f * s;
    float spacing = st->rows[S_TYPE][2].b ? 0.05f * tS : 0.0f;
    if (spacing > 0.0f)
        TextSpaced(dl, fn->uiBold, tS, ImVec2(left, y), A(th->ink), sec.title, spacing);
    else
        Text(dl, fn->uiBold, tS, ImVec2(left, y), A(th->ink), sec.title);
    y += tS * 1.34f + 5.0f * s;

    // 副标题
    Text(dl, fn->ui, 12.0f * s, ImVec2(left, y), A(th->ink2), sec.sub);

    // ---- 右上角（从右往左排：指示灯 / 序号 / 时钟 / 版本）----
    float right  = pMax.x - padX;
    float metaCy = pMin.y + 24.0f * s + 4.0f * s + 12.0f * s;

    // 呼吸指示灯（最右）
    if (st->rows[S_DATA][0].b)
    {
        float period = st->rows[S_DATA][2].f;
        if (period < 0.5f) period = 0.5f;
        float ph = (float)fmod((double)c->now, (double)period) / period;
        float pulse = 0.5f - 0.5f * cosf(ph * 6.2831853f);

        ImVec2 dc(right - 3.5f * s, metaCy);
        SoftBlob(dl, dc, (7.0f + 5.0f * pulse) * s, A(Rgba(150, 165, 185, 0.45f)), 10);
        dl->AddCircleFilled(dc, 3.5f * s, A(th->accentB), 24);
        right -= 7.0f * s + 9.0f * s;
    }

    // 时钟
    {
        char clock[16];
        time_t tt = time(nullptr);
        struct tm lt;
        localtime_s(&lt, &tt);
        snprintf(clock, sizeof(clock), "%02d:%02d:%02d", lt.tm_hour, lt.tm_min, lt.tm_sec);

        float fs = 12.0f * s;
        ImFont* f = st->rows[S_TYPE][0].b ? fn->mono : fn->ui;
        ImVec2 ts = Measure(f, fs, clock);
        float w = ts.x + 20.0f * s;
        float h = fs * 1.34f + 8.0f * s;
        ImVec2 mn(right - w, metaCy - h * 0.5f), mx(right, metaCy + h * 0.5f);
        FillRoundRect(dl, mn, mx, 7.0f * s, A(th->chipBg));
        StrokeRoundRect(dl, mn, mx, 7.0f * s, A(th->hair), 1.0f);
        TextCentered(dl, f, fs, mn, mx, A(th->ink), clock);
        right -= w + 9.0f * s;
    }

    // 分隔线
    dl->AddLine(ImVec2(pMin.x, pMin.y + headH), ImVec2(pMax.x, pMin.y + headH),
                A(th->hair), 1.0f);
}

// ------------------------------------------------------------------ 行
void UI::Row(int si, int ri, float top)
{
    const RowDef& def = kSections[si].rows[ri];
    RowRuntime&   rt  = st->rows[si][ri];

    bool trans = st->rows[S_MOTION][0].b && !st->reduceMotion;
    float ra = 1.0f;
    if (trans)
    {
        const float dur = fmaxf(0.08f,
                                st->rows[S_MOTION][4].f * 0.001f);
        float t = (float)((c->now - st->sectionT) -
                          (0.02 + 0.04 * ri) * (dur / 0.26f)) / dur;
        ra = st->rows[S_MOTION][1].b ? EaseSpring(t) : EaseRise(t);
    }
    float dy = (1.0f - ra) * 8.0f * s;

    ImVec2 mn(pMin.x, top + dy);
    ImVec2 mx(pMax.x, top + rowH + dy);
    float cy = (mn.y + mx.y) * 0.5f;

    // 悬停底色
    bool hovered = ImGui::IsMouseHoveringRect(mn, mx);
    rt.hover = Approach(rt.hover, hovered ? 1.0f : 0.0f, 14.0f, c->dt);
    if (rt.hover > 0.01f)
    {
        float k = st->rows[S_MOTION][5].f / 45.0f;
        float a = AlphaOf(th->rowHover) * rt.hover * k;
        FillRoundRect(dl, mn, mx, 0.0f, A(WithAlpha(th->rowHover, a)));
    }

    // 分隔线
    if (ri > 0 && st->rows[S_LAYOUT][1].b)
        dl->AddLine(ImVec2(pMin.x + padX, top), ImVec2(pMax.x - padX, top), A(th->hair), 1.0f);

    // 文字
    float nameS = st->nameSize * s;
    float descS = 12.0f * s;
    float gap   = st->lineGap * s;
    ImFont* nf  = (st->nameWeight >= 600.0f) ? fn->uiBold : fn->ui;
    float nameH = nameS * 1.34f;
    float descH = descS * 1.34f;
    float blockH = def.desc[0] ? nameH + gap + descH : nameH;
    float ty = cy - blockH * 0.5f;

    ImVec2 namePos(pMin.x + padX, ty);
    Text(dl, nf, nameS, namePos, A(th->ink, ra), def.name);
    if (st->nameWeight >= 700.0f)
        Text(dl, nf, nameS, ImVec2(namePos.x + 0.55f, namePos.y), A(th->ink, ra), def.name);

    Text(dl, fn->ui, descS, ImVec2(pMin.x + padX, ty + nameH + gap), A(th->ink3, ra), def.desc);

    // ---- 控件 ----
    float ctrlRight = pMax.x - padX;

    if (def.kind == RowKind::Toggle)
    {
        float sw = 54.0f * s, sh = 30.0f * s;
        ImVec2 a(ctrlRight - sw, cy - sh * 0.5f);
        ImVec2 b(ctrlRight, cy + sh * 0.5f);

        bool on = (def.ref != Ref::None) ? st->RefBool(def.ref, si, ri) : rt.b;
        char id[32];
        snprintf(id, sizeof(id), "##sw%d_%d", si, ri);

        bool hv = false, held = false;
        bool clicked = wg::SwitchInput(id, a, b, hv, held);
        if (clicked)
        {
            on = !on;
            rt.b = on;  // 与 ref 状态保持同步，持久化时读到的才是当前值
            if (def.ref != Ref::None) st->SetRefBool(def.ref, on);
            if (def.ref == Ref::PerfMode)
            {
                // 一键预设而非总闸：开关三项特效，之后可单独调整
                auto setRow = [&](int sec, int row, bool v) {
                    st->rows[sec][row].b = v;
                };
                setRow(S_GENERAL, G_BLUR, !on);
                setRow(S_GENERAL, G_TILT, !on);
                setRow(S_LOOK, 2, !on);
                st->snowOn = !on;
            }
            const ImVec2 mouse = ImGui::GetIO().MousePos;
            rt.rippleOffset = ImVec2((mouse.x - a.x) / sw, (mouse.y - a.y) / sh);
            rt.rippleTime = c->now;
        }
        rt.press = Approach(rt.press, held ? 1.0f : 0.0f, 26.0f, c->dt);
        wg::SwitchDraw(dl, a, b, s, on, rt.knob, rt.knobVel, rt.press, *th, hv,
                       st->rows[S_MOTION][1].b);
        const float phase = float((c->now - rt.rippleTime) / 0.62);
        if (phase >= 0 && phase < 1)
        {
            dl->PushClipRect(a, b, true);
            wg::Ripple(dl, ImVec2(a.x + rt.rippleOffset.x * sw, a.y + rt.rippleOffset.y * sh),
                       a, b, phase, *th);
            dl->PopClipRect();
        }
    }
    else if (def.kind == RowKind::Slider)
    {
        float ctrlW = 330.0f * s;
        float maxW  = (pMax.x - padX) - (pMin.x + padX) - 180.0f * s;
        if (ctrlW > maxW) ctrlW = maxW;
        if (ctrlW < 160.0f * s) ctrlW = 160.0f * s;

        ImVec2 a(ctrlRight - ctrlW, cy - 13.0f * s);
        ImVec2 b(ctrlRight, cy + 13.0f * s);

        float v = st->RefFloat(def.ref, si, ri);
        char id[32];
        snprintf(id, sizeof(id), "##sl%d_%d", si, ri);

        bool hv = false, act = false;
        const bool changed = wg::SliderInput(id, a, b, s, def.min, def.max, def.step,
                                             &v, rt.pop, hv, act);
        if (changed && def.ref != Ref::None)
            st->SetRefFloat(def.ref, v);
        rt.f = v;

        char label[32];
        FormatValue(def, v, label, sizeof(label));
        const float shown = rt.slider.Sample(v, c->now, trans);
        wg::SliderDraw(dl, a, b, s, *th, fn->mono, def.min, def.max, shown, label, rt.pop, hv, act);
    }
    else if (def.kind == RowKind::Key)
    {
        float x = ctrlRight;
        for (int i = def.keyCount - 1; i >= 0; --i)
        {
            ImVec2 sz = wg::KbdSize(s, fn->mono, def.keys[i]);
            ImVec2 a(x - sz.x, cy - sz.y * 0.5f);
            ImVec2 b(x, cy + sz.y * 0.5f);
            wg::Kbd(dl, a, b, s, *th, fn->mono, def.keys[i]);
            x -= sz.x + 5.0f * s;
        }
    }
    else if (def.kind == RowKind::Meta)
    {
        float fs = 12.5f * s;
        ImFont* font = def.metaBold ? fn->uiBold : fn->ui;
        ImVec2 ts = Measure(font, fs, def.meta);
        Text(dl, font, fs, ImVec2(ctrlRight - ts.x, cy - ts.y * 0.5f), A(th->ink2, ra),
             def.meta);
    }
}

// ------------------------------------------------------------------ 变声页
// 模式切换 + 模型列表，数据来自 Python 核心（bridge 快照），
// 点击通过 bridge 命令写回核心并持久化到同一份 config.json。
void UI::DrawRvcBody()
{
    const BridgeSnapshot& core = c->core;
    // 设备下拉菜单状态（UI 对象每帧重建，用静态变量保存）
    static int deviceMenu = -1;          // -1 关，0 麦克风，1 输出
    static std::string deviceFilter;     // 搜索关键字
    static float deviceMenuScroll = 0.0f;
    static float deviceMenuScrollTarget = 0.0f;
    static int deviceMenuToggleFrame = -1;
    static ImVec2 deviceMenuRect[2];
    const float left = pMin.x + padX;
    const float right = pMax.x - padX;
    const float width = right - left;
    float y = bodyTop + 18.0f * s;

    auto label = [&](const char* text, float size, ImU32 col, float x, float top) {
        Text(dl, fn->ui, size, ImVec2(x, top), col, text);
    };
    auto jsonEscape = [](const std::string& in) {
        std::string out;
        for (char ch : in)
        {
            if (ch == '"' || ch == '\\') out += '\\';
            out += ch;
        }
        return out;
    };
    auto send = [&](const char* method, const std::string& params) {
        if (c->bridge) c->bridge->SendCommand(method, params);
    };

    // ---- 主控台（模型 / 隧道 / 延迟统计，与 Qt 版一致）----
    {
        ImVec2 mn(left, y), mx(right, y + 46.0f * s);
        FillRoundRect(dl, mn, mx, 10.0f * s, A(th->chipBg, 0.55f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        const std::string modelName =
            !core.loadedModel.empty() ? core.loadedModel
            : !core.currentModel.empty() ? core.currentModel
                                         : "未选择模型";
        Text(dl, fn->uiBold, 14.0f * s,
             ImVec2(mn.x + 14.0f * s, mn.y + 7.0f * s),
             A(th->ink), modelName.c_str());
        const ImVec2 nameExt = Measure(fn->uiBold, 14.0f * s,
                                       modelName.c_str());
        const bool localMode = core.mode == "local" &&
                               st->railMode != RailMode::Cloud;
        const std::string tunnelText =
            localMode
                ? "本地模式"
                : (core.tunnelActive ? "SSH 隧道: 已建立"
                                     : "SSH 隧道: 未建立");
        label(tunnelText.c_str(), 12.0f * s,
              A(core.tunnelActive && !localMode
                    ? Rgba(61, 220, 132, 1.0f) : th->ink2),
              mn.x + 24.0f * s + nameExt.x, mn.y + 9.0f * s);
        char stats[256];
        auto ms = [](double v, const char* fmt, char* buf,
                     size_t n) {
            if (v < 0) snprintf(buf, n, "—");
            else snprintf(buf, n, fmt, v);
        };
        char e2e[32], rtt[32], inf[32], bufMs[32];
        ms(core.e2eMs, "≈%.0f ms", e2e, sizeof(e2e));
        ms(core.rttMs, "%.0f ms", rtt, sizeof(rtt));
        ms(core.inferenceMs, "%.1f ms", inf, sizeof(inf));
        if (core.audioActive)
            snprintf(bufMs, sizeof(bufMs), "%.0f ms", core.bufferMs);
        else
            snprintf(bufMs, sizeof(bufMs), "—");
        snprintf(stats, sizeof(stats),
                 "端到端 %s   网络往返 %s   云端推理 %s   "
                 "播放缓冲 %s   丢块 / 欠载 %lld/%lld"
                 "（近1分钟 %lld/%lld）",
                 e2e, rtt, inf, bufMs, core.dropped, core.underruns,
                 core.recentDropped, core.recentUnderruns);
        dl->PushClipRect(mn, mx, true);
        label(stats, 12.0f * s, A(th->ink2),
              mn.x + 14.0f * s, mn.y + 26.0f * s);
        dl->PopClipRect();
        y += 46.0f * s + 12.0f * s;
    }

    // ---- 设备（下拉列表选择） ----
    label("设备", 13.0f * s, A(th->ink2), left, y);
    {
        const char* refresh = "刷新设备";
        const ImVec2 extent = Measure(fn->ui, 12.0f * s, refresh);
        ImVec2 mn(right - extent.x - 20.0f * s, y - 3.0f * s);
        ImVec2 mx(right, y + extent.y + 5.0f * s);
        const bool hover = core.connected &&
                           ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 8.0f * s,
                      A(hover ? th->rowHover : th->chipBg));
        TextCentered(dl, fn->ui, 12.0f * s, mn, mx, A(th->ink2), refresh);
        if (hover && ImGui::IsMouseClicked(0))
            send("refresh_devices", "{}");
    }
    y += 24.0f * s;
    {
        const float devH = 40.0f * s;
        const float devW = (width - 10.0f * s) * 0.5f;
        struct DevBox {
            const char* kind; const char* title;
            const std::string* current;
            const std::vector<std::string>* list;
        };
        const DevBox boxes[2] = {
            { "mic", "麦克风", &core.micDevice, &core.inputDevices },
            { "output", "输出", &core.outputDevice, &core.outputDevices },
        };
        for (int i = 0; i < 2; ++i)
        {
            ImVec2 mn(left + i * (devW + 10.0f * s), y);
            ImVec2 mx(mn.x + devW, y + devH);
            const bool hover = core.connected && !core.streaming &&
                               ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(hover ? th->rowHover : th->chipBg, 0.8f));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
            label(boxes[i].title, 11.0f * s, A(th->ink2),
                  mn.x + 12.0f * s, mn.y + 4.0f * s);
            const std::string shown = boxes[i].current->empty()
                ? "未发现设备" : *boxes[i].current;
            dl->PushClipRect(mn, ImVec2(mx.x - 8.0f * s, mx.y), true);
            label(shown.c_str(), 12.5f * s, A(th->ink),
                  mn.x + 12.0f * s, mn.y + 19.0f * s);
            dl->PopClipRect();
            // 整框任意位置点击展开/收起（无三角图标，界面更干净）
            if (hover && ImGui::IsMouseClicked(0))
            {
                deviceMenu = (deviceMenu == i) ? -1 : i;
                deviceFilter.clear();
                deviceMenuScroll = deviceMenuScrollTarget = 0.0f;
                deviceMenuRect[0] = mn;
                deviceMenuRect[1] = mx;
                deviceMenuToggleFrame = ImGui::GetFrameCount();
            }
        }
        y += devH + 12.0f * s;
    }

    // ---- 模型列表头 ----
    label("模型", 13.0f * s, A(th->ink2), left, y);
    {
        const char* refresh = "刷新";
        const ImVec2 extent = Measure(fn->ui, 12.0f * s, refresh);
        ImVec2 mn(right - extent.x - 20.0f * s, y - 3.0f * s);
        ImVec2 mx(right, y + extent.y + 5.0f * s);
        const bool hover = core.connected &&
                           ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 8.0f * s,
                      A(hover ? th->rowHover : th->chipBg));
        TextCentered(dl, fn->ui, 12.0f * s, mn, mx, A(th->ink2), refresh);
        if (hover && ImGui::IsMouseClicked(0))
            send("refresh_models", "{}");
    }
    y += 26.0f * s;

    if (!core.connected)
    {
        label("核心未连接：先启动 Python 桥接（cd src 后 py -m client.ui_bridge）",
              13.0f * s, A(th->ink2), left, y);
        return;
    }
    // 服务器模型在前，本地文件在后；同名只显示服务器那条。
    std::vector<BridgeModel> allModels = core.remoteModels;
    for (const BridgeModel& m : core.models)
    {
        bool dup = false;
        for (const BridgeModel& r : core.remoteModels)
            if (r.name == m.name) dup = true;
        if (!dup) allModels.push_back(m);
    }
    if (allModels.empty())
    {
        dl->PushClipRect(ImVec2(left, y),
                         ImVec2(right, bodyBot - 150.0f * s), true);
        label("本地模型目录为空，把 .pth 放进下面目录后点刷新：",
              13.0f * s, A(th->ink2), left, y + 4.0f * s);
        {
            std::string rest = core.localModelsDir;
            float py = y + 26.0f * s;
            while (!rest.empty() && py < bodyBot - 158.0f * s)
            {
                size_t cut = rest.size();
                while (cut > 1 &&
                       Measure(fn->ui, 12.0f * s,
                               rest.substr(0, cut).c_str()).x >
                           width)
                    --cut;
                label(rest.substr(0, cut).c_str(), 12.0f * s,
                      A(th->ink3), left, py);
                rest = rest.substr(cut);
                py += 17.0f * s;
            }
        }
        dl->PopClipRect();
    }

    // ---- 模型行（可滚轮滚动） ----
    const float rowH2 = 46.0f * s;
    const float listTop = y;
    const float listBot = bodyBot - 150.0f * s;
    const float content = rowH2 * (float)allModels.size();
    const float limit = fmaxf(0.0f, content - (listBot - listTop));
    float& offset = st->scroll[S_RVC];
    float& target = st->scrollTarget[S_RVC];
    const auto& io = ImGui::GetIO();
    if (ImGui::IsMouseHoveringRect(ImVec2(pMin.x, listTop),
                                   ImVec2(pMax.x, listBot)) &&
        !io.MouseDown[0])
        target -= io.MouseWheel * rowH2 * 1.25f;
    target = fmaxf(0.0f, fminf(target, limit));
    offset = st->reduceMotion ? target : Approach(offset, target, 22, c->dt);
    if (fabsf(offset - target) < 0.05f) offset = target;

    dl->PushClipRect(ImVec2(pMin.x, listTop), ImVec2(pMax.x, listBot), true);
    for (size_t i = 0; i < allModels.size(); ++i)
    {
        const BridgeModel& model = allModels[i];
        const float top = listTop + rowH2 * (float)i - offset;
        if (top + rowH2 < listTop || top > listBot) continue;
        ImVec2 mn(left, top + 3.0f * s);
        ImVec2 mx(right, top + rowH2 - 3.0f * s);
        const bool selected = model.name == core.currentModel;
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(selected ? th->chipBg
                                 : (hover ? th->rowHover : th->chipBg),
                        selected || hover ? 1.0f : 0.45f));
        if (selected)
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->accentB), 1.2f);

        const float nameSize = 14.0f * s;
        const ImVec2 nameExtent = Measure(fn->uiBold, nameSize,
                                          model.name.c_str());
        Text(dl, fn->uiBold, nameSize,
             ImVec2(mn.x + 14.0f * s,
                    mn.y + ((mx.y - mn.y) - nameExtent.y) * 0.5f),
             A(th->ink), model.name.c_str());

        char meta[96];
        if (model.size >= 1024 * 1024)
            snprintf(meta, sizeof(meta), "%s · %.1f MB",
                     model.source.c_str(),
                     (double)model.size / (1024.0 * 1024.0));
        else
            snprintf(meta, sizeof(meta), "%s · %.1f KB",
                     model.source.c_str(), (double)model.size / 1024.0);
        const ImVec2 metaExtent = Measure(fn->ui, 12.0f * s, meta);
        float metaRight = mx.x - 14.0f * s;
        if (selected)
        {
            const bool loaded =
                model.state.find("已加载") != std::string::npos ||
                model.state.find("使用中") != std::string::npos;
            const char* badge = loaded ? "使用中" : "已选择";
            const ImVec2 badgeExtent = Measure(fn->ui, 11.0f * s, badge);
            ImVec2 bmn(metaRight - badgeExtent.x - 16.0f * s,
                       mn.y + ((mx.y - mn.y) - badgeExtent.y) * 0.5f - 3.0f * s);
            ImVec2 bmx(metaRight,
                       mn.y + ((mx.y - mn.y) + badgeExtent.y) * 0.5f + 3.0f * s);
            FillRoundRect(dl, bmn, bmx, 7.0f * s, A(th->accentB));
            TextCentered(dl, fn->ui, 11.0f * s, bmn, bmx,
                         A(th->night ? Rgba(24, 28, 34, 1.0f)
                                     : Rgba(240, 244, 248, 1.0f)), badge);
            metaRight = bmn.x - 10.0f * s;
        }
        Text(dl, fn->ui, 12.0f * s,
             ImVec2(metaRight - metaExtent.x,
                    mn.y + ((mx.y - mn.y) - metaExtent.y) * 0.5f),
             A(th->ink2), meta);

        if (hover && ImGui::IsMouseClicked(0) && core.busy.empty())
            send("select_model", "{\"name\":\"" +
                 jsonEscape(model.name) + "\"}");
    }
    dl->PopClipRect();

    // ---- 模型操作：上传到云端 / 使用 ----
    {
        const float btnY = bodyBot - 142.0f * s;
        const float btnW = (width - 10.0f * s) * 0.5f;
        const bool isLocal = [&]() {
            for (const BridgeModel& m : core.models)
                if (m.name == core.currentModel) return true;
            return false;
        }();
        const bool inList = [&]() {
            for (const BridgeModel& m : allModels)
                if (m.name == core.currentModel) return true;
            return false;
        }();
        const bool hasModel = inList;
        const bool canUse = hasModel && core.busy.empty() &&
            (core.mode == "local" || core.tunnelActive ||
             core.serverConnected);
        struct ModelBtn { const char* text; const char* method;
                          bool enabled; bool primary; };
        const ModelBtn btns[2] = {
            { "上传到云端", "upload_model",
              hasModel && isLocal && core.mode != "local" &&
                  core.busy.empty(), false },
            { "使用", "use_model", canUse, true },
        };
        for (int i = 0; i < 2; ++i)
        {
            ImVec2 mn(left + i * (btnW + 10.0f * s), btnY);
            ImVec2 mx(mn.x + btnW, btnY + 38.0f * s);
            const bool hover = btns[i].enabled &&
                               ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(btns[i].primary && btns[i].enabled
                                ? th->accentB
                                : (hover ? th->rowHover : th->chipBg),
                            btns[i].enabled ? 1.0f : 0.45f));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair),
                            1.0f);
            TextCentered(dl, fn->uiBold, 13.0f * s, mn, mx,
                         A(btns[i].primary && btns[i].enabled
                               ? (th->night
                                      ? Rgba(24, 28, 34, 1.0f)
                                      : Rgba(240, 244, 248, 1.0f))
                               : th->ink,
                           btns[i].enabled ? 1.0f : 0.5f),
                         btns[i].text);
            if (hover && ImGui::IsMouseClicked(0))
                send(btns[i].method,
                     "{\"name\":\"" +
                         jsonEscape(core.currentModel) + "\"}");
        }
    }

    // ---- 开始/停止 + 状态 ----
    {
        const float btnH = 42.0f * s;
        const float btnY = bodyBot - 92.0f * s;
        ImVec2 mn(left, btnY);
        ImVec2 mx(right, btnY + btnH);
        const bool busy = !core.busy.empty();
        const bool hover = core.connected && !busy &&
                           ImGui::IsMouseHoveringRect(mn, mx);
        // 忙碌/变声状态平滑过渡，不硬切
        static float busyAnim = 0.0f;
        busyAnim = Approach(busyAnim, busy ? 1.0f : 0.0f, 14.0f, c->dt);
        const ImU32 btnCol = LerpColor(
            core.streaming ? Rgba(220, 38, 38, 1.0f) : th->accentB,
            th->chipBg, busyAnim * 0.45f);
        FillRoundRect(dl, mn, mx, 12.0f * s, A(btnCol));
        const char* btnText = busy ? "处理中"
                              : (core.streaming ? "停止变声"
                                                : "开始变声");
        const ImU32 btnInk = core.streaming
            ? Rgba(255, 255, 255, 1.0f)
            : (th->night ? Rgba(24, 28, 34, 1.0f)
                         : Rgba(240, 244, 248, 1.0f));
        // 播放/停止图标：PanelUI 字体里没有对应字形，按其风格
        // 矢量绘制（圆角三角 / 圆角方块），与文字一起居中。
        const ImVec2 textExt = Measure(fn->uiBold, 15.0f * s, btnText);
        const float iconW = 22.0f * s;
        const float totalW = iconW + textExt.x;
        const float startX = (mn.x + mx.x - totalW) * 0.5f;
        const float centerY = (mn.y + mx.y) * 0.5f;
        if (busy)
        {
            // 旋转弧线加载动画（矢量绘制，与 PanelUI 风格一致）
            const float cx = startX + 6.0f * s;
            const float r = 7.0f * s;
            const float a0 = (float)c->now * 5.0f;
            dl->PathArcTo(ImVec2(cx, centerY), r, a0,
                          a0 + 4.2f, 24);
            dl->PathStroke(A(btnInk), ImDrawFlags_None, 2.2f * s);
        }
        else
        {
            if (core.streaming)
            {
                FillRoundRect(
                    dl,
                    ImVec2(startX, centerY - 6.0f * s),
                    ImVec2(startX + 12.0f * s, centerY + 6.0f * s),
                    3.0f * s, A(btnInk));
            }
            else
            {
                dl->AddTriangleFilled(
                    ImVec2(startX + 1.0f * s, centerY - 7.0f * s),
                    ImVec2(startX + 1.0f * s, centerY + 7.0f * s),
                    ImVec2(startX + 13.0f * s, centerY),
                    A(btnInk));
            }
        }
        Text(dl, fn->uiBold, 15.0f * s,
             ImVec2(startX + iconW, centerY - textExt.y * 0.5f),
             A(btnInk), btnText);
        if (hover && ImGui::IsMouseClicked(0))
            send(core.streaming ? "stop_streaming" : "start_streaming",
                 "{}");

        std::string status = !core.lastError.empty() ? core.lastError
                             : core.statusText;
        if (status.empty())
            status = core.serverConnected ? "已连接服务器"
                     : "未连接服务器（开始变声时自动连接）";
        dl->PushClipRect(ImVec2(left, btnY + btnH),
                         ImVec2(right, bodyBot), true);
        {
            // 状态文字按宽度折行（最多两行），小窗口也不溢出
            const float maxW = width;
            std::string line;
            float lineY = btnY + btnH + 8.0f * s;
            int lines = 0;
            auto flush = [&]() {
                if (line.empty() || lines >= 2) return;
                label(line.c_str(), 12.0f * s,
                      A(!core.lastError.empty()
                            ? Rgba(248, 113, 113, 1.0f) : th->ink2),
                      left, lineY);
                lineY += 17.0f * s;
                ++lines;
                line.clear();
            };
            for (size_t i = 0; i < status.size();)
            {
                size_t len = 1;
                const unsigned char ch =
                    static_cast<unsigned char>(status[i]);
                if (ch >= 0xF0) len = 4;
                else if (ch >= 0xE0) len = 3;
                else if (ch >= 0xC0) len = 2;
                if (i + len > status.size()) len = status.size() - i;
                const std::string next =
                    line + status.substr(i, len);
                if (!line.empty() &&
                    Measure(fn->ui, 12.0f * s, next.c_str()).x > maxW)
                {
                    flush();
                    if (lines >= 2) break;
                    line = status.substr(i, len);
                }
                else
                {
                    line = next;
                }
                i += len;
            }
            flush();
        }
        if (core.streaming)
        {
            char stats[160];
            snprintf(stats, sizeof(stats),
                     "往返 %.0f ms · 推理 %.0f ms · 缓冲 %.0f ms · "
                     "丢块 %lld · 欠载 %lld",
                     core.rttMs < 0 ? 0 : core.rttMs,
                     core.inferenceMs < 0 ? 0 : core.inferenceMs,
                     core.bufferMs, core.dropped, core.underruns);
            label(stats, 11.5f * s, A(th->ink3), left,
                  bodyBot - 16.0f * s);
        }
        dl->PopClipRect();
    }
    // ---- 设备下拉菜单（覆盖层） ----
    if (deviceMenu >= 0 && core.connected)
    {
        const bool isMic = deviceMenu == 0;
        const std::vector<std::string>& list =
            isMic ? core.inputDevices : core.outputDevices;
        const std::string& current =
            isMic ? core.micDevice : core.outputDevice;
        const char* kind = isMic ? "mic" : "output";

        const auto& io2 = ImGui::GetIO();
        if (ImGui::IsKeyPressed(ImGuiKey_Escape))
            deviceMenu = -1;

        auto containsCI = [](const std::string& hay,
                             const std::string& needle) {
            if (needle.empty()) return true;
            auto lower = [](std::string v) {
                for (char& c : v)
                    if (c >= 'A' && c <= 'Z') c += 32;
                return v;
            };
            return lower(hay).find(lower(needle)) != std::string::npos;
        };
        std::vector<const std::string*> filtered;
        for (const std::string& d : list)
            if (containsCI(d, deviceFilter)) filtered.push_back(&d);

        const float menuW = fminf(width, 560.0f * s);
        const float rowH3 = 32.0f * s;
        const float headH2 = 38.0f * s;
        // 菜单限高且完全收在面板内：优先在框下方展开，
        // 下方不够且上方更宽敞时向上展开，高度按可用空间收缩。
        const float spaceBelow = bodyBot - deviceMenuRect[1].y - 12.0f * s;
        const float spaceAbove = deviceMenuRect[0].y - bodyTop - 12.0f * s;
        const bool openUp = spaceBelow < 220.0f * s &&
                            spaceAbove > spaceBelow;
        const float avail = openUp ? spaceAbove : spaceBelow;
        const float listH = fmaxf(
            rowH3 * 3.0f,
            fminf(320.0f * s,
                  fminf(rowH3 * (float)filtered.size(),
                        avail - headH2)));
        ImVec2 mn(deviceMenuRect[0].x,
                  openUp ? deviceMenuRect[0].y - headH2 - listH - 6.0f * s
                         : deviceMenuRect[1].y + 6.0f * s);
        if (mn.x + menuW > right) mn.x = right - menuW;
        if (mn.x < left) mn.x = left;
        mn.y = fmaxf(bodyTop + 6.0f * s,
                     fminf(mn.y, bodyBot - headH2 - listH - 6.0f * s));
        ImVec2 mx(mn.x + menuW, mn.y + headH2 + listH);

        // 继承面板玻璃视觉：同一套渐变（半透，能透出面板的
        // 模糊背景与星光），无阴影，顶部一条内高光。
        FillRoundRectVGradient(dl, mn, mx, 14.0f * s,
                               A(th->glassTop), A(th->glassBot));
        FillRoundRect(dl, mn, mx, 14.0f * s,
                      A(th->night ? Rgba(10, 12, 16, 0.42f)
                                  : Rgba(255, 255, 255, 0.30f)));
        StrokeRoundRect(dl, mn, mx, 14.0f * s, A(th->glassLine), 1.0f);
        dl->AddLine(ImVec2(mn.x + 14.0f * s, mn.y + 1.0f),
                    ImVec2(mx.x - 14.0f * s, mn.y + 1.0f),
                    A(Rgba(255, 255, 255, th->night ? 0.10f : 0.45f)),
                    1.0f);

        // 设备筛选标签（无搜索框）
        {
            const char* chips[] = { "全部", "WASAPI", "MME",
                                    "DirectSound", "WDM-KS" };
            float cx = mn.x + 10.0f * s;
            for (const char* chip : chips)
            {
                const ImVec2 ext = Measure(fn->ui, 11.5f * s, chip);
                ImVec2 cmn(cx, mn.y + 10.0f * s);
                ImVec2 cmx(cx + ext.x + 18.0f * s, mn.y + 28.0f * s);
                const bool active =
                    (std::string(chip) == "全部" && deviceFilter.empty()) ||
                    deviceFilter == chip;
                const bool hover =
                    ImGui::IsMouseHoveringRect(cmn, cmx);
                FillRoundRect(dl, cmn, cmx, 7.0f * s,
                              A(active ? th->accentB
                                       : (hover ? th->rowHover
                                                : th->chipBg)));
                TextCentered(dl, fn->ui, 11.5f * s, cmn, cmx,
                             A(active
                                   ? (th->night
                                          ? Rgba(24, 28, 34, 1.0f)
                                          : Rgba(240, 244, 248, 1.0f))
                                   : th->ink2),
                             chip);
                if (hover && ImGui::IsMouseClicked(0))
                {
                    deviceFilter =
                        std::string(chip) == "全部" ? "" : chip;
                    deviceMenuScroll = deviceMenuScrollTarget = 0.0f;
                }
                cx = cmx.x + 6.0f * s;
            }
            char count[48];
            snprintf(count, sizeof(count), "%zu / %zu",
                     filtered.size(), list.size());
            const ImVec2 ext = Measure(fn->ui, 11.5f * s, count);
            label(count, 11.5f * s, A(th->ink3),
                  mx.x - ext.x - 12.0f * s, mn.y + 12.0f * s);
        }

        // 列表滚动：仅菜单展开且鼠标在菜单内时滚轮滚动，
        // 不显示滚动条；选择仍需点击，不会误切设备。
        const float listTop2 = mn.y + headH2;
        const float limit2 =
            fmaxf(0.0f, rowH3 * (float)filtered.size() - listH);
        if (ImGui::IsMouseHoveringRect(mn, mx))
            deviceMenuScrollTarget -= io2.MouseWheel * rowH3 * 2.0f;
        deviceMenuScrollTarget =
            fmaxf(0.0f, fminf(deviceMenuScrollTarget, limit2));
        deviceMenuScroll = st->reduceMotion
            ? deviceMenuScrollTarget
            : Approach(deviceMenuScroll, deviceMenuScrollTarget,
                       26.0f, c->dt);
        if (fabsf(deviceMenuScroll - deviceMenuScrollTarget) < 0.05f)
            deviceMenuScroll = deviceMenuScrollTarget;
        dl->PushClipRect(ImVec2(mn.x, listTop2), mx, true);
        for (size_t i = 0; i < filtered.size(); ++i)
        {
            const float top = listTop2 + rowH3 * (float)i -
                              deviceMenuScroll;
            if (top + rowH3 < listTop2 || top > mx.y) continue;
            ImVec2 rmn(mn.x + 6.0f * s, top + 2.0f * s);
            ImVec2 rmx(mx.x - 6.0f * s, top + rowH3 - 2.0f * s);
            const bool selected = *filtered[i] == current;
            const bool hover = ImGui::IsMouseHoveringRect(rmn, rmx);
            if (selected || hover)
                FillRoundRect(dl, rmn, rmx, 8.0f * s,
                              A(selected ? th->chipBg : th->rowHover));
            dl->PushClipRect(rmn, ImVec2(rmx.x - 8.0f * s, rmx.y),
                             true);
            label(filtered[i]->c_str(), 12.5f * s,
                  A(selected ? th->ink : th->ink2),
                  rmn.x + 10.0f * s, rmn.y + 6.0f * s);
            dl->PopClipRect();
            if (hover && ImGui::IsMouseClicked(0))
            {
                send("set_device",
                     std::string("{\"kind\":\"") + kind +
                     "\",\"label\":\"" +
                     jsonEscape(*filtered[i]) + "\"}");
                deviceMenu = -1;
            }
        }
        dl->PopClipRect();

        // 点击菜单外关闭（展开的那次点击不算）
        if (ImGui::IsMouseClicked(0) &&
            ImGui::GetFrameCount() > deviceMenuToggleFrame &&
            !ImGui::IsMouseHoveringRect(mn, mx) &&
            !ImGui::IsMouseHoveringRect(deviceMenuRect[0],
                                        deviceMenuRect[1]))
            deviceMenu = -1;
    }
}

// 参数页：预设 / F0 / 精度 / 参数滑杆 / 开关，数据来自 Python
// 核心的 PARAM_DEFS，控件按 PanelUI 风格设计（玻璃行、胶囊值、
// 圆角滑杆）。拖动时节流下发，松手必发最终值。
void UI::DrawParamsBody()
{
    const BridgeSnapshot& core = c->core;
    const float left = pMin.x + padX;
    const float right = pMax.x - padX;
    const float width = right - left;
    static float scroll = 0.0f, scrollTarget = 0.0f;
    static bool advancedOpen = false;
    static std::string dragKey;
    static double dragValue = 0.0;
    static double lastSent = 0.0;

    auto label = [&](const char* text, float size, ImU32 col,
                     float x, float top) {
        Text(dl, fn->ui, size, ImVec2(x, top), col, text);
    };
    auto send = [&](const char* method, const std::string& params) {
        if (c->bridge) c->bridge->SendCommand(method, params);
    };

    if (!core.connected || core.paramDefs.empty())
    {
        label("等待 Python 核心连接…", 14.0f * s, A(th->ink2),
              left, bodyTop + 24.0f * s);
        label("核心启动后这里会显示预设与全部推理参数。",
              12.5f * s, A(th->ink3), left, bodyTop + 48.0f * s);
        return;
    }

    // 内容总高（用于滚动范围）
    const float rowH2 = 52.0f * s;
    // 预设 + F0 + 精度 + 咬字开关 + 基础参数 + 独占开关 + 高级模式头
    float contentH = 18.0f * s + 24.0f * s + 34.0f * s + 18.0f * s
                   + 24.0f * s + 38.0f * s + 18.0f * s
                   + 24.0f * s + 38.0f * s + 18.0f * s
                   + rowH2 + 10.0f * s;
    auto pageHeight = [&](const char* page) {
        float h = 30.0f * s;
        for (const auto& def : core.paramDefs)
            if (def.page == page) h += rowH2;
        return h;
    };
    contentH += pageHeight("basic") + rowH2 + 10.0f * s;
    // 效果机架：标题 + 预设行 + 每效果开关行与参数滑杆
    contentH += 30.0f * s + 38.0f * s;
    contentH += rowH2 * (float)core.fx.size();
    contentH += 44.0f * s + 16.0f * s;
    if (advancedOpen)
        contentH += pageHeight("rvc") + pageHeight("streaming");
    const float limit = fmaxf(0.0f, contentH - bodyH);
    const auto& io = ImGui::GetIO();
    if (ImGui::IsMouseHoveringRect(ImVec2(pMin.x, bodyTop),
                                   ImVec2(pMax.x, bodyBot)) &&
        dragKey.empty())
        scrollTarget -= io.MouseWheel * 56.0f * s;
    scrollTarget = fmaxf(0.0f, fminf(scrollTarget, limit));
    scroll = st->reduceMotion ? scrollTarget
                              : Approach(scroll, scrollTarget, 22.0f, c->dt);
    if (fabsf(scroll - scrollTarget) < 0.05f) scroll = scrollTarget;

    dl->PushClipRect(ImVec2(pMin.x, bodyTop), ImVec2(pMax.x, bodyBot),
                     true);
    float y = bodyTop + 18.0f * s - scroll;

    // ---- 延迟预设 ----
    label("延迟预设", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    {
        float cx = left;
        for (const std::string& name : core.presetNames)
        {
            const ImVec2 ext = Measure(fn->ui, 12.5f * s, name.c_str());
            ImVec2 mn(cx, y), mx(cx + ext.x + 24.0f * s, y + 30.0f * s);
            if (mx.x > right) { cx = left; y += 38.0f * s;
                                mn = ImVec2(cx, y);
                                mx = ImVec2(cx + ext.x + 24.0f * s,
                                            y + 30.0f * s); }
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            const bool active = name == core.lastPreset;
            FillRoundRect(dl, mn, mx, 9.0f * s,
                          A(active ? th->accentB
                                   : (hover ? th->rowHover
                                            : th->chipBg)));
            StrokeRoundRect(dl, mn, mx, 9.0f * s, A(th->hair), 1.0f);
            TextCentered(dl, fn->ui, 12.5f * s, mn, mx,
                         A(active ? (th->night
                                         ? Rgba(24, 28, 34, 1.0f)
                                         : Rgba(240, 244, 248, 1.0f))
                                  : th->ink),
                         name.c_str());
            if (hover && ImGui::IsMouseClicked(0))
                send("apply_preset",
                     "{\"name\":\"" + name + "\"}");
            cx = mx.x + 8.0f * s;
        }
        y += 34.0f * s + 18.0f * s;
    }

    // ---- 分段选择（F0 / 精度）----
    auto segmented = [&](const char* title,
                         const std::vector<std::string>& options,
                         const std::string& current,
                         const char* paramKey) {
        label(title, 13.0f * s, A(th->ink2), left, y);
        y += 24.0f * s;
        const float segW = (width - 10.0f * s *
                            (float)(options.size() - 1)) /
                           (float)options.size();
        for (size_t i = 0; i < options.size(); ++i)
        {
            ImVec2 mn(left + (float)i * (segW + 10.0f * s), y);
            ImVec2 mx(mn.x + segW, y + 38.0f * s);
            const bool active = options[i] == current;
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(active ? th->accentB
                                   : (hover ? th->rowHover : th->chipBg)));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
            TextCentered(dl, fn->uiBold, 13.5f * s, mn, mx,
                         A(active ? (th->night
                                         ? Rgba(24, 28, 34, 1.0f)
                                         : Rgba(240, 244, 248, 1.0f))
                                  : th->ink),
                         options[i].c_str());
            if (hover && ImGui::IsMouseClicked(0) && !active)
                send("set_param",
                     std::string("{\"key\":\"") + paramKey +
                         "\",\"value\":\"" + options[i] + "\"}");
        }
        y += 38.0f * s + 18.0f * s;
    };
    segmented("F0 提取方法", { "pm", "rmvpe", "fcpe" },
              core.f0Method, "f0_method");
    segmented("推理精度", { "auto", "fp16", "fp32" },
              core.precisionMode, "precision_mode");

    auto toggleRow = [&](const char* title, const char* desc,
                         bool on, const char* method) {
        ImVec2 mn(left, y), mx(right, y + rowH2 - 6.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover ? th->rowHover : th->chipBg, 0.55f));
        label(title, 13.5f * s, A(th->ink),
              mn.x + 14.0f * s, mn.y + 7.0f * s);
        label(desc, 11.5f * s, A(th->ink2, 0.88f),
              mn.x + 14.0f * s, mn.y + 26.0f * s);
        ImVec2 tmn(mx.x - 58.0f * s, mn.y + 11.0f * s);
        ImVec2 tmx(mx.x - 14.0f * s, mn.y + 35.0f * s);
        FillRoundRect(dl, tmn, tmx, 12.0f * s,
                      A(on ? th->accentB : th->track));
        const float knobX = on ? tmx.x - 12.0f * s
                               : tmn.x + 12.0f * s;
        dl->AddCircleFilled(ImVec2(knobX, (tmn.y + tmx.y) * 0.5f),
                            9.0f * s, A(Rgba(255, 255, 255, 1.0f)));
        if (hover && ImGui::IsMouseClicked(0))
            send(method, on ? "{\"value\":false}" : "{\"value\":true}");
        y += rowH2;
    };

    // ---- 参数滑杆 ----
    auto fmtValue = [](const BridgeParamDef& def, double v) {
        char buf[64];
        if (def.step >= 1.0)
            snprintf(buf, sizeof(buf), "%.0f", v);
        else if (def.step >= 0.05)
            snprintf(buf, sizeof(buf), "%.2f", v);
        else
            snprintf(buf, sizeof(buf), "%.2f", v);
        std::string out = buf;
        if (!def.unit.empty()) out += " " + def.unit;
        return out;
    };
    auto drawPage = [&](const char* page, const char* title) {
        label(title, 13.0f * s, A(th->ink2), left, y + 4.0f * s);
        y += 30.0f * s;
        for (const BridgeParamDef& def : core.paramDefs)
        {
            if (def.page != page) continue;
            double value = def.def;
            if (auto it = core.params.find(def.key);
                it != core.params.end())
                value = it->second;
            const bool dragging = dragKey == def.key;
            if (dragging) value = dragValue;

            ImVec2 mn(left, y), mx(right, y + rowH2 - 6.0f * s);
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(hover || dragging ? th->rowHover
                                              : th->chipBg,
                            0.55f));
            label(def.label.c_str(), 13.5f * s, A(th->ink),
                  mn.x + 14.0f * s, mn.y + 7.0f * s);
            // 值胶囊
            const std::string shown = fmtValue(def, value);
            const ImVec2 vext = Measure(fn->ui, 12.0f * s, shown.c_str());
            ImVec2 vmn(mx.x - vext.x - 30.0f * s, mn.y + 6.0f * s);
            ImVec2 vmx(mx.x - 10.0f * s, mn.y + 26.0f * s);
            FillRoundRect(dl, vmn, vmx, 7.0f * s, A(th->chipBg));
            TextCentered(dl, fn->ui, 12.0f * s, vmn, vmx, A(th->ink2),
                         shown.c_str());
            // 滑杆轨道
            const float trackX0 = mn.x + 14.0f * s;
            const float trackX1 = mx.x - 14.0f * s;
            const float trackY = mn.y + 36.0f * s;
            const float t = def.max > def.min
                ? (float)((value - def.min) / (def.max - def.min))
                : 0.0f;
            FillRoundRect(dl, ImVec2(trackX0, trackY - 2.5f * s),
                          ImVec2(trackX1, trackY + 2.5f * s),
                          2.5f * s, A(th->track));
            FillRoundRect(dl, ImVec2(trackX0, trackY - 2.5f * s),
                          ImVec2(trackX0 + (trackX1 - trackX0) * t,
                                 trackY + 2.5f * s),
                          2.5f * s, A(th->accentB));
            const ImVec2 knob(trackX0 + (trackX1 - trackX0) * t, trackY);
            dl->AddCircleFilled(knob, (dragging ? 9.0f : 7.5f) * s,
                                A(Rgba(255, 255, 255, 1.0f)));
            dl->AddCircle(knob, (dragging ? 9.0f : 7.5f) * s,
                          A(th->hair), 24, 1.0f);

            // 拖动交互（整行可拖）
            if (hover && ImGui::IsMouseClicked(0))
            {
                dragKey = def.key;
                dragValue = value;
            }
            if (dragging)
            {
                if (io.MouseDown[0])
                {
                    const float nt = Saturate(
                        (io.MousePos.x - trackX0) / (trackX1 - trackX0));
                    double nv = def.min + nt * (def.max - def.min);
                    if (def.step > 0)
                        nv = round(nv / def.step) * def.step;
                    dragValue = fmax(def.min, fmin(def.max, nv));
                    if (c->now - lastSent > 0.15)
                    {
                        lastSent = c->now;
                        char params[160];
                        snprintf(params, sizeof(params),
                                 "{\"key\":\"%s\",\"value\":%.4f}",
                                 def.key.c_str(), dragValue);
                        send("set_param", params);
                    }
                }
                else
                {
                    char params[160];
                    snprintf(params, sizeof(params),
                             "{\"key\":\"%s\",\"value\":%.4f}",
                             def.key.c_str(), dragValue);
                    send("set_param", params);
                    dragKey.clear();
                }
            }
            y += rowH2;
        }
    };

    // 咬字算法：推理精度下面、基础参数上面；带录制干声与干声状态
    {
        ImVec2 mn(left, y), mx(right, y + rowH2 - 6.0f * s);
        FillRoundRect(dl, mn, mx, 10.0f * s, A(th->chipBg, 0.55f));
        label("启用咬字算法", 13.5f * s, A(th->ink),
              mn.x + 14.0f * s, mn.y + 7.0f * s);
        const std::string desc = core.recordingActive
            ? ("录制中… 已录制 " +
               std::to_string((int)core.recordingElapsed) +
               " 秒，请连续说话")
            : (core.articulationStatus.empty()
                   ? "云端干声: 未检测" : core.articulationStatus);
        const bool padOk =
            desc.find("✓") != std::string::npos ||
            desc.find("已上传") != std::string::npos;
        label(desc.c_str(), 11.5f * s,
              A(padOk ? Rgba(61, 220, 132, 1.0f) : th->ink2, 0.95f),
              mn.x + 14.0f * s, mn.y + 26.0f * s);
        // 录制干声按钮
        ImVec2 bmn(mx.x - 196.0f * s, mn.y + 8.0f * s);
        ImVec2 bmx(mx.x - 76.0f * s, mn.y + 38.0f * s);
        const bool bHover = ImGui::IsMouseHoveringRect(bmn, bmx);
        FillRoundRect(dl, bmn, bmx, 9.0f * s,
                      A(core.recordingActive
                            ? Rgba(220, 38, 38, 1.0f)
                            : th->accentB));
        TextCentered(dl, fn->uiBold, 12.5f * s, bmn, bmx,
                     A(core.recordingActive
                           ? Rgba(255, 255, 255, 1.0f)
                           : (th->night
                                  ? Rgba(24, 28, 34, 1.0f)
                                  : Rgba(240, 244, 248, 1.0f))),
                     core.recordingActive ? "取消录制" : "录制干声");
        if (bHover && ImGui::IsMouseClicked(0))
            send(core.recordingActive ? "cancel_recording"
                                      : "record_articulation",
                 "{}");
        // 开关
        ImVec2 tmn(mx.x - 58.0f * s, mn.y + 11.0f * s);
        ImVec2 tmx(mx.x - 14.0f * s, mn.y + 35.0f * s);
        FillRoundRect(dl, tmn, tmx, 12.0f * s,
                      A(core.articulation ? th->accentB : th->track));
        dl->AddCircleFilled(
            ImVec2(core.articulation ? tmx.x - 12.0f * s
                                     : tmn.x + 12.0f * s,
                   (tmn.y + tmx.y) * 0.5f),
            9.0f * s, A(Rgba(255, 255, 255, 1.0f)));
        if (ImGui::IsMouseHoveringRect(tmn, tmx) &&
            ImGui::IsMouseClicked(0))
            send("set_articulation",
                 core.articulation ? "{\"value\":false}"
                                   : "{\"value\":true}");
        y += rowH2 + 10.0f * s;
    }
    drawPage("basic", "基础参数");
    // WASAPI 独占：基础参数下面、高级模式上面
    toggleRow("WASAPI 独占模式",
              "降低延迟，独占输出设备（目前实测切屏等其他场景可能会有卡音）",
              core.wasapiExclusive, "set_wasapi");
    y += 10.0f * s;


    // ---- 效果机架（RVC 推理后执行，默认全关）----
    label(core.mode == "local"
              ? "效果机架（RVC 推理后，本地服务执行，默认全关）"
              : "效果机架（RVC 推理后，云端执行，默认全关）",
          13.0f * s, A(th->ink2), left, y + 4.0f * s);
    y += 30.0f * s;
    {
        const struct { const char* label; const char* preset; }
            fxPresets[3] = { { "极简原声", "minimal" },
                             { "连麦清透", "clear" },
                             { "全部关闭", "off" } };
        float cx = left;
        for (const auto& preset : fxPresets)
        {
            const ImVec2 ext = Measure(fn->ui, 12.5f * s, preset.label);
            ImVec2 mn(cx, y), mx(cx + ext.x + 24.0f * s, y + 30.0f * s);
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 9.0f * s,
                          A(hover ? th->rowHover : th->chipBg));
            StrokeRoundRect(dl, mn, mx, 9.0f * s, A(th->hair), 1.0f);
            TextCentered(dl, fn->ui, 12.5f * s, mn, mx, A(th->ink),
                         preset.label);
            if (hover && ImGui::IsMouseClicked(0))
                send("fx_preset",
                     std::string("{\"preset\":\"") + preset.preset +
                         "\"}");
            cx = mx.x + 8.0f * s;
        }
        y += 38.0f * s;
    }
    for (const BridgeFx& fx : core.fx)
    {
        // 单行布局：开关 + 效果名 + 参数滑杆同行，省空间不重复。
        // 关闭时参数变淡且不可拖动。
        ImVec2 mn(left, y), mx(right, y + rowH2 - 6.0f * s);
        const bool rowHover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(rowHover ? th->rowHover : th->chipBg, 0.55f));
        const float dim = fx.enabled ? 1.0f : 0.5f;
        // 开关（略小但不难按）
        ImVec2 tmn(mn.x + 12.0f * s, mn.y + 12.0f * s);
        ImVec2 tmx(mn.x + 50.0f * s, mn.y + 34.0f * s);
        FillRoundRect(dl, tmn, tmx, 11.0f * s,
                      A(fx.enabled ? th->accentB : th->track));
        dl->AddCircleFilled(
            ImVec2(fx.enabled ? tmx.x - 11.0f * s
                              : tmn.x + 11.0f * s,
                   (tmn.y + tmx.y) * 0.5f),
            8.0f * s, A(Rgba(255, 255, 255, 1.0f)));
        if (ImGui::IsMouseHoveringRect(tmn, tmx) &&
            ImGui::IsMouseClicked(0))
            send("set_fx",
                 "{\"name\":\"" + fx.name +
                     "\",\"key\":\"enabled\",\"value\":" +
                     (fx.enabled ? "false" : "true") + "}");
        // 效果名
        const ImVec2 nameExt = Measure(fn->ui, 13.5f * s,
                                       fx.label.c_str());
        label(fx.label.c_str(), 13.5f * s, A(th->ink, dim),
              mn.x + 62.0f * s,
              mn.y + (rowH2 - 6.0f * s - nameExt.y) * 0.5f);
        // 参数滑杆区
        const float zoneX0 = mn.x + 62.0f * s +
                             fmaxf(nameExt.x, 92.0f * s) + 16.0f * s;
        const float zoneX1 = mx.x - 12.0f * s;
        const int count = (int)fx.params.size();
        const float cellW = count > 0
            ? (zoneX1 - zoneX0 - 14.0f * s * (float)(count - 1)) /
                  (float)count
            : 0.0f;
        for (int pi = 0; pi < count; ++pi)
        {
            const BridgeFxParam& param = fx.params[pi];
            const std::string dragId =
                "fx:" + fx.name + "." + param.key;
            const bool dragging = dragKey == dragId;
            const double value = dragging ? dragValue : param.value;
            const float cx0 = zoneX0 + (float)pi * (cellW + 14.0f * s);
            const float cx1 = cx0 + cellW;
            label(param.label.c_str(), 11.5f * s, A(th->ink2, dim),
                  cx0, mn.y + 6.0f * s);
            char shown[64];
            snprintf(shown, sizeof(shown), "%g%s", value,
                     param.unit.c_str());
            const ImVec2 vext = Measure(fn->ui, 11.5f * s, shown);
            label(shown, 11.5f * s, A(th->ink2, dim),
                  cx1 - vext.x, mn.y + 6.0f * s);
            const float trackY = mn.y + 34.0f * s;
            const float t = param.max > param.min
                ? (float)((value - param.min) /
                          (param.max - param.min))
                : 0.0f;
            FillRoundRect(dl, ImVec2(cx0, trackY - 2.5f * s),
                          ImVec2(cx1, trackY + 2.5f * s),
                          2.5f * s, A(th->track, dim));
            FillRoundRect(dl, ImVec2(cx0, trackY - 2.5f * s),
                          ImVec2(cx0 + cellW * t, trackY + 2.5f * s),
                          2.5f * s, A(th->accentB, dim));
            dl->AddCircleFilled(ImVec2(cx0 + cellW * t, trackY),
                                (dragging ? 8.0f : 6.5f) * s,
                                A(Rgba(255, 255, 255, 1.0f), dim));
            // 关闭时不可调
            if (!fx.enabled) continue;
            ImVec2 hmn(cx0 - 4.0f * s, mn.y + 20.0f * s);
            ImVec2 hmx(cx1 + 4.0f * s, mx.y);
            if (ImGui::IsMouseHoveringRect(hmn, hmx) &&
                ImGui::IsMouseClicked(0))
            {
                dragKey = dragId;
                dragValue = value;
            }
            if (dragging)
            {
                auto sendFx = [&]() {
                    char params[224];
                    snprintf(params, sizeof(params),
                             "{\"name\":\"%s\",\"key\":\"%s\","
                             "\"value\":%.3f}",
                             fx.name.c_str(), param.key.c_str(),
                             dragValue);
                    send("set_fx", params);
                };
                if (io.MouseDown[0])
                {
                    const float nt = Saturate(
                        (io.MousePos.x - cx0) / cellW);
                    dragValue =
                        param.min + nt * (param.max - param.min);
                    if (c->now - lastSent > 0.15)
                    {
                        lastSent = c->now;
                        sendFx();
                    }
                }
                else
                {
                    sendFx();
                    dragKey.clear();
                }
            }
        }
        y += rowH2;
    }

    // ---- 高级模式（RVC 参数 + 流式高级，默认收起）----
    {
        ImVec2 mn(left, y), mx(right, y + 38.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover ? th->rowHover : th->chipBg, 0.55f));
        // 小三角（矢量绘制）：收起朝右，展开朝下
        const ImVec2 c(mn.x + 20.0f * s, mn.y + 19.0f * s);
        if (advancedOpen)
            dl->AddTriangleFilled(
                ImVec2(c.x - 5.0f * s, c.y - 3.0f * s),
                ImVec2(c.x + 5.0f * s, c.y - 3.0f * s),
                ImVec2(c.x, c.y + 4.0f * s), A(th->ink2));
        else
            dl->AddTriangleFilled(
                ImVec2(c.x - 3.0f * s, c.y - 5.0f * s),
                ImVec2(c.x - 3.0f * s, c.y + 5.0f * s),
                ImVec2(c.x + 4.0f * s, c.y), A(th->ink2));
        {
            const ImVec2 tExt = Measure(fn->ui, 13.5f * s, "高级模式");
            label("高级模式", 13.5f * s, A(th->ink),
                  mn.x + 36.0f * s,
                  mn.y + (38.0f * s - tExt.y) * 0.5f);
            const char* hint =
                "RVC 参数与流式高级，调错可能导致无声或音质变差";
            const ImVec2 hExt = Measure(fn->ui, 11.5f * s, hint);
            label(hint, 11.5f * s, A(th->ink2, 0.88f),
                  mn.x + 110.0f * s,
                  mn.y + (38.0f * s - hExt.y) * 0.5f);
        }
        if (hover && ImGui::IsMouseClicked(0))
            advancedOpen = !advancedOpen;
        y += 44.0f * s;
    }
    if (advancedOpen)
    {
        drawPage("rvc", "RVC 参数");
        drawPage("streaming", "流式高级");
    }

    dl->PopClipRect();
}

// 云端页：服务商预设 / SSH 信息 / 登录指令识别 / 显卡 / 隧道 /
// 日志。输入框按 PanelUI 风格新设计（玻璃底、聚焦描边、密码掩码），
// 密码与令牌只进 Python 会话内存，状态里只有 has_password 标记。
void UI::DrawCloudBody()
{
    const BridgeSnapshot& core = c->core;
    const float left = pMin.x + padX;
    const float right = pMax.x - padX;
    const float width = right - left;
    static float scroll = 0.0f, scrollTarget = 0.0f;
    static std::string focused;
    static std::map<std::string, std::string> edits;
    static bool notesOpenState = false;

    auto label = [&](const char* text, float size, ImU32 col,
                     float x, float top) {
        Text(dl, fn->ui, size, ImVec2(x, top), col, text);
    };
    auto send = [&](const char* method, const std::string& params) {
        if (c->bridge) c->bridge->SendCommand(method, params);
    };
    auto jsonEscape = [](const std::string& in) {
        std::string out;
        for (char ch : in)
        {
            if (ch == '"' || ch == '\\') out += '\\';
            if (ch == '\n') { out += "\\n"; continue; }
            out += ch;
        }
        return out;
    };

    if (!core.connected && core.cloudPresets.empty())
    {
        label("等待 Python 核心连接…", 14.0f * s, A(th->ink2),
              left, bodyTop + 24.0f * s);
        return;
    }

    const auto& io = ImGui::GetIO();
    const float rowH2 = 46.0f * s;
    float contentH = 18.0f * s;
    contentH += 24.0f * s + 38.0f * s + 14.0f * s;   // 预设
    contentH += rowH2 * 5 + 14.0f * s;                // SSH 字段
    contentH += 24.0f * s + 38.0f * s + 14.0f * s;   // 显卡
    contentH += 44.0f * s + 14.0f * s;                // 按钮
    contentH += 24.0f * s + 92.0f * s + 14.0f * s;   // 部署进度
    contentH += 44.0f * s * 2 + 14.0f * s;            // 部署按钮组
    contentH += 24.0f * s + rowH2 + 14.0f * s;        // AutoDL
    contentH += 24.0f * s + 150.0f * s + 14.0f * s;  // 日志
    contentH += 38.0f * s + 16.0f * s;                // 注意事项头
    if (notesOpenState && !core.cloudNotes.empty())
    {
        const float maxW = width - 8.0f * s;
        int lines = 0;
        std::string line;
        const std::string& text = core.cloudNotes;
        for (size_t i = 0; i < text.size();)
        {
            if (text[i] == '\n')
            {
                if (!line.empty()) ++lines;
                line.clear(); ++i; continue;
            }
            size_t len = 1;
            const unsigned char ch =
                static_cast<unsigned char>(text[i]);
            if (ch >= 0xF0) len = 4;
            else if (ch >= 0xE0) len = 3;
            else if (ch >= 0xC0) len = 2;
            if (i + len > text.size()) len = text.size() - i;
            const std::string next = line + text.substr(i, len);
            if (!line.empty() &&
                Measure(fn->ui, 12.0f * s, next.c_str()).x > maxW)
            {
                ++lines;
                line = text.substr(i, len);
            }
            else line = next;
            i += len;
        }
        if (!line.empty()) ++lines;
        contentH += lines * 17.0f * s + 16.0f * s;
    }
    const float limit = fmaxf(0.0f, contentH - bodyH);
    if (ImGui::IsMouseHoveringRect(ImVec2(pMin.x, bodyTop),
                                   ImVec2(pMax.x, bodyBot)) &&
        focused.empty())
        scrollTarget -= io.MouseWheel * 56.0f * s;
    scrollTarget = fmaxf(0.0f, fminf(scrollTarget, limit));
    scroll = st->reduceMotion ? scrollTarget
                              : Approach(scroll, scrollTarget, 22.0f, c->dt);
    if (fabsf(scroll - scrollTarget) < 0.05f) scroll = scrollTarget;

    dl->PushClipRect(ImVec2(pMin.x, bodyTop), ImVec2(pMax.x, bodyBot),
                     true);
    float y = bodyTop + 18.0f * s - scroll;

    // 文本输入框：点击聚焦打字，Enter/失焦提交，Esc 取消，Ctrl+V 粘贴
    auto textField = [&](const char* key, const char* title,
                         const std::string& snapshotValue,
                         const char* placeholder, bool password,
                         float x, float w, float top) {
        ImVec2 mn(x, top), mx(x + w, top + rowH2 - 6.0f * s);
        const bool isFocused = focused == key;
        if (!isFocused) edits[key] = snapshotValue;
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover || isFocused ? th->rowHover : th->chipBg,
                        0.55f));
        if (isFocused)
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->accentB),
                            1.2f);
        label(title, 11.0f * s, A(th->ink2, 0.88f),
              mn.x + 12.0f * s, mn.y + 5.0f * s);
        std::string shown = edits[key];
        if (password && !shown.empty())
            shown = std::string(shown.size(), '*');
        const bool empty = shown.empty();
        dl->PushClipRect(ImVec2(mn.x + 10.0f * s, mn.y),
                         ImVec2(mx.x - 8.0f * s, mx.y), true);
        label(empty ? placeholder : shown.c_str(), 13.0f * s,
              A(empty ? th->ink3 : th->ink),
              mn.x + 12.0f * s, mn.y + 20.0f * s);
        if (isFocused &&
            fmod(c->now, 1.0) < 0.55)
        {
            const ImVec2 ext = Measure(fn->ui, 13.0f * s,
                                       shown.c_str());
            const float cx = mn.x + 13.0f * s + ext.x;
            dl->AddLine(ImVec2(cx, mn.y + 21.0f * s),
                        ImVec2(cx, mn.y + 36.0f * s),
                        A(th->ink), 1.2f);
        }
        dl->PopClipRect();
        if (hover && ImGui::IsMouseClicked(0))
            focused = key;
        if (isFocused)
        {
            for (ImWchar ch : io.InputQueueCharacters)
            {
                if (ch < 0x20) continue;
                char buf[8]; int n = 0;
                if (ch < 0x80) buf[n++] = (char)ch;
                else if (ch < 0x800)
                {
                    buf[n++] = (char)(0xC0 | (ch >> 6));
                    buf[n++] = (char)(0x80 | (ch & 0x3F));
                }
                else
                {
                    buf[n++] = (char)(0xE0 | (ch >> 12));
                    buf[n++] = (char)(0x80 | ((ch >> 6) & 0x3F));
                    buf[n++] = (char)(0x80 | (ch & 0x3F));
                }
                edits[key].append(buf, (size_t)n);
            }
            if (ImGui::IsKeyPressed(ImGuiKey_Backspace) &&
                !edits[key].empty())
            {
                size_t pos = edits[key].size() - 1;
                while (pos > 0 &&
                       (static_cast<unsigned char>(edits[key][pos]) &
                        0xC0) == 0x80)
                    --pos;
                edits[key].resize(pos);
            }
            if (io.KeyCtrl && ImGui::IsKeyPressed(ImGuiKey_V))
            {
                if (const char* clip = ImGui::GetClipboardText())
                    edits[key] += clip;
            }
            auto commit = [&]() {
                send("set_cloud_field",
                     std::string("{\"key\":\"") + key +
                         "\",\"value\":\"" +
                         jsonEscape(edits[key]) + "\"}");
                focused.clear();
            };
            if (ImGui::IsKeyPressed(ImGuiKey_Enter) ||
                ImGui::IsKeyPressed(ImGuiKey_KeypadEnter))
                commit();
            else if (ImGui::IsKeyPressed(ImGuiKey_Escape))
                focused.clear();
            else if (ImGui::IsMouseClicked(0) && !hover)
                commit();
        }
    };
    auto button = [&](const char* text, float x, float w, float top,
                      bool primary, const char* method) {
        ImVec2 mn(x, top), mx(x + w, top + 38.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(primary ? th->accentB
                                : (hover ? th->rowHover : th->chipBg)));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        TextCentered(dl, fn->uiBold, 13.0f * s, mn, mx,
                     A(primary ? (th->night
                                      ? Rgba(24, 28, 34, 1.0f)
                                      : Rgba(240, 244, 248, 1.0f))
                               : th->ink),
                     text);
        if (hover && ImGui::IsMouseClicked(0))
            send(method, "{}");
    };

    // ---- 服务商预设 ----
    label("云服务器 (SSH)", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    {
        const float segW = (width - 10.0f * s *
                            (float)(core.cloudPresets.size() - 1)) /
                           fmaxf(1.0f, (float)core.cloudPresets.size());
        for (size_t i = 0; i < core.cloudPresets.size(); ++i)
        {
            ImVec2 mn(left + (float)i * (segW + 10.0f * s), y);
            ImVec2 mx(mn.x + segW, y + 38.0f * s);
            const bool active = core.cloudPresets[i] == core.cloudPreset;
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(active ? th->accentB
                                   : (hover ? th->rowHover : th->chipBg)));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
            TextCentered(dl, fn->uiBold, 13.5f * s, mn, mx,
                         A(active ? (th->night
                                         ? Rgba(24, 28, 34, 1.0f)
                                         : Rgba(240, 244, 248, 1.0f))
                                  : th->ink),
                         core.cloudPresets[i].c_str());
            if (hover && ImGui::IsMouseClicked(0) && !active)
                send("apply_cloud_preset",
                     "{\"preset\":\"" + core.cloudPresets[i] + "\"}");
        }
        y += 38.0f * s + 14.0f * s;
    }

    // ---- SSH 字段 ----
    const float gap = 10.0f * s;
    textField("cloud_host", "SSH 地址", core.cloudHost,
              "如 connect.xxx.seetacloud.com", false,
              left, width * 0.52f, y);
    textField("cloud_port", "端口", core.cloudPort, "22", false,
              left + width * 0.52f + gap, width * 0.18f, y);
    textField("cloud_user", "用户名", core.cloudUser, "root", false,
              left + width * 0.70f + gap * 2,
              width * 0.30f - gap * 2, y);
    y += rowH2;
    textField("cloud_password", "密码（仅本次会话）", "",
              core.hasPassword ? "已填写（重新输入可覆盖）"
                               : "SSH 密码", true,
              left, width * 0.48f, y);
    textField("cloud_key_path", "私钥路径", core.cloudKeyPath,
              "如 C:\\Users\\you\\.ssh\\id_ed25519", false,
              left + width * 0.48f + gap, width * 0.52f - gap, y);
    y += rowH2;
    textField("ssh_command", "登录指令", core.sshCommand,
              "粘贴 ssh -p 端口 root@主机 后点识别", false,
              left, width - 96.0f * s, y);
    button("识别", right - 86.0f * s, 86.0f * s, y + 1.0f * s,
           false, "recognize_ssh");
    y += rowH2;
    textField("cloud_install_dir", "远程工作目录",
              core.cloudInstallDir, "/root/rvc-cloud", false,
              left, width - 96.0f * s, y);
    button("探测目录", right - 86.0f * s, 86.0f * s, y + 1.0f * s,
           false, "cloud_probe_dir");
    y += rowH2;
    textField("server_token", "服务器令牌（仅本次会话）", "",
              core.hasToken ? "已读取（重新输入可覆盖）"
                            : "留空则建隧道时自动读取", true,
              left, width, y);
    y += rowH2 + 14.0f * s;

    // ---- 显卡 ----
    label("显卡", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    {
        const float segW = (width - 96.0f * s - gap * 2) * 0.5f;
        for (size_t i = 0; i < core.gpuTypes.size(); ++i)
        {
            ImVec2 mn(left + (float)i * (segW + gap), y);
            ImVec2 mx(mn.x + segW, y + 38.0f * s);
            const bool active = core.gpuTypes[i] == core.gpuType;
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(active ? th->accentB
                                   : (hover ? th->rowHover : th->chipBg)));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
            TextCentered(dl, fn->uiBold, 13.5f * s, mn, mx,
                         A(active ? (th->night
                                         ? Rgba(24, 28, 34, 1.0f)
                                         : Rgba(240, 244, 248, 1.0f))
                                  : th->ink),
                         core.gpuTypes[i].c_str());
            if (hover && ImGui::IsMouseClicked(0) && !active)
                send("set_gpu_type",
                     "{\"gpu_type\":\"" + core.gpuTypes[i] + "\"}");
        }
        button("检测显卡", right - 86.0f * s, 86.0f * s, y,
               false, "cloud_detect_gpu");
        y += 38.0f * s + 14.0f * s;
    }

    // ---- 隧道与测试 ----
    {
        const float btnW = (width - gap) * 0.5f;
        button(core.tunnelActive ? "断开隧道" : "一键建立隧道",
               left, btnW, y, !core.tunnelActive, "toggle_tunnel");
        button("测试连接", left + btnW + gap, btnW, y,
               false, "cloud_test");
        y += 44.0f * s + 14.0f * s;
    }

    // ---- 一键部署 ----
    label("部署与服务", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    {
        ImVec2 mn(left, y), mx(right, y + 92.0f * s);
        FillRoundRect(dl, mn, mx, 10.0f * s, A(th->chipBg, 0.55f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        label("一键部署进度", 12.5f * s, A(th->ink),
              mn.x + 14.0f * s, mn.y + 10.0f * s);
        if (core.deployRunning || core.deployDone)
        {
            char elapsed[64];
            snprintf(elapsed, sizeof(elapsed), "已用 %02d:%02d%s",
                     core.deployElapsed / 60, core.deployElapsed % 60,
                     core.deployDone ? " (总耗时)" : "");
            const ImVec2 ext = Measure(fn->ui, 12.0f * s, elapsed);
            label(elapsed, 12.0f * s, A(th->ink2),
                  mx.x - ext.x - 14.0f * s, mn.y + 10.0f * s);
        }
        const std::string status = core.deployRunning
            ? ("正在一键部署… " + core.deployStep)
            : core.deployMessage;
        dl->PushClipRect(mn, mx, true);
        label(status.c_str(), 12.5f * s,
              A(core.deployDone && !core.deployOk
                    ? Rgba(235, 120, 120, 1.0f) : th->ink2),
              mn.x + 14.0f * s, mn.y + 34.0f * s);
        // 进度条：部署中为流动条，完成为满/空
        ImVec2 bmn(mn.x + 14.0f * s, mn.y + 64.0f * s);
        ImVec2 bmx(mx.x - 14.0f * s, mn.y + 72.0f * s);
        FillRoundRect(dl, bmn, bmx, 4.0f * s, A(th->track));
        if (core.deployRunning)
        {
            const float span = bmx.x - bmn.x;
            const float seg = span * 0.3f;
            float pos = fmodf((float)c->now * 0.35f, 1.3f) * span -
                        seg;
            FillRoundRect(dl,
                          ImVec2(bmn.x + fmaxf(0.0f, pos), bmn.y),
                          ImVec2(bmn.x + fminf(span, pos + seg),
                                 bmx.y),
                          4.0f * s, A(th->accentB));
        }
        else if (core.deployDone && core.deployOk)
            FillRoundRect(dl, bmn, bmx, 4.0f * s, A(th->accentB));
        dl->PopClipRect();
        y += 92.0f * s + 14.0f * s;
    }
    {
        static std::string confirmAction;
        const struct { const char* text; const char* method;
                       const char* params; int kind; } grid[10] = {
            { "一键部署并启动云端", "cloud_deploy", "{}", 1 },
            { "启动", "cloud_service",
              "{\"action\":\"start\"}", 0 },
            { "停止", "cloud_service",
              "{\"action\":\"stop\"}", 0 },
            { "重启", "cloud_service",
              "{\"action\":\"restart\"}", 0 },
            { "刷新状态", "cloud_service",
              "{\"action\":\"status\"}", 0 },
            { "环境修复", "confirm:cloud_repair", "{}", 0 },
            { "下载日志", "cloud_download_log", "{}", 0 },
            { "删除部署", "confirm:cloud_delete", "{}", 2 },
            { "建立隧道", "toggle_tunnel", "{}", 0 },
            { "测试连接", "cloud_test", "{}", 0 },
        };
        const float cellW = (width - gap * 4) / 5.0f;
        for (int i = 0; i < 10; ++i)
        {
            const float bx = left + (float)(i % 5) * (cellW + gap);
            const float by = y + (float)(i / 5) * 44.0f * s;
            ImVec2 mn(bx, by), mx(bx + cellW, by + 38.0f * s);
            const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
            const bool primary = grid[i].kind == 1;
            const bool danger = grid[i].kind == 2;
            FillRoundRect(dl, mn, mx, 10.0f * s,
                          A(primary ? th->accentB
                                    : (hover ? th->rowHover
                                             : th->chipBg)));
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair),
                            1.0f);
            TextCentered(dl, fn->uiBold, 12.5f * s, mn, mx,
                         A(primary ? (th->night
                                          ? Rgba(24, 28, 34, 1.0f)
                                          : Rgba(240, 244, 248, 1.0f))
                                   : (danger
                                          ? Rgba(235, 120, 120, 1.0f)
                                          : th->ink)),
                         grid[i].text);
            if (hover && ImGui::IsMouseClicked(0))
            {
                const std::string method = grid[i].method;
                if (method.rfind("confirm:", 0) == 0)
                    confirmAction = method.substr(8);
                else
                    send(method.c_str(), grid[i].params);
            }
        }
        y += 44.0f * s * 2 + 14.0f * s;
        // 危险操作确认弹窗
        if (!confirmAction.empty())
        {
            const bool isDelete = confirmAction == "cloud_delete";
            ImVec2 mn(pMin.x + 60.0f * s, bodyTop + 60.0f * s);
            ImVec2 mx(pMax.x - 60.0f * s, bodyTop + 210.0f * s);
            FillRoundRect(dl, ImVec2(pMin.x, bodyTop),
                          ImVec2(pMax.x, bodyBot), 0,
                          A(Rgba(0, 0, 0, 0.45f)));
            FillRoundRectVGradient(dl, mn, mx, 14.0f * s,
                                   A(th->glassTop), A(th->glassBot));
            FillRoundRect(dl, mn, mx, 14.0f * s,
                          A(th->night ? Rgba(10, 12, 16, 0.55f)
                                      : Rgba(255, 255, 255, 0.45f)));
            StrokeRoundRect(dl, mn, mx, 14.0f * s,
                            A(th->glassLine), 1.0f);
            label(isDelete ? "删除部署" : "环境修复",
                  15.0f * s, A(th->ink), mn.x + 18.0f * s,
                  mn.y + 16.0f * s);
            label(isDelete
                      ? "将停止云端服务并删除整个安装目录，"
                        "其中的云端模型也会一并删除且不可恢复。"
                      : "将删除云端 venv 并重新安装依赖，"
                        "然后重启服务。",
                  12.5f * s, A(th->ink2), mn.x + 18.0f * s,
                  mn.y + 48.0f * s);
            if (isDelete)
                label(core.cloudInstallDir.c_str(), 12.5f * s,
                      A(th->ink2), mn.x + 18.0f * s,
                      mn.y + 70.0f * s);
            const float btnW = (mx.x - mn.x - 46.0f * s) * 0.5f;
            auto modalButton = [&](const char* text, float x,
                                   bool primary, bool accept) {
                ImVec2 bmn(x, mx.y - 54.0f * s);
                ImVec2 bmx(x + btnW, mx.y - 16.0f * s);
                const bool hover =
                    ImGui::IsMouseHoveringRect(bmn, bmx);
                FillRoundRect(dl, bmn, bmx, 10.0f * s,
                              A(primary
                                    ? Rgba(200, 80, 80, 1.0f)
                                    : (hover ? th->rowHover
                                             : th->chipBg)));
                TextCentered(dl, fn->uiBold, 13.0f * s, bmn, bmx,
                             A(primary
                                   ? Rgba(255, 255, 255, 1.0f)
                                   : th->ink),
                             text);
                if (hover && ImGui::IsMouseClicked(0))
                {
                    if (accept)
                        send(confirmAction.c_str(), "{}");
                    confirmAction.clear();
                }
            };
            modalButton("取消", mn.x + 18.0f * s, false, false);
            modalButton(isDelete ? "确定删除" : "继续",
                        mn.x + 28.0f * s + btnW, true, true);
        }
    }

    // ---- AutoDL ----
    label("AutoDL 与日志", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    textField("autodl_token", "Token（仅本次会话）", "",
              core.hasAutodlToken ? "已填写（重新输入可覆盖）"
                                  : "AutoDL Token", true,
              left, width * 0.36f, y);
    textField("autodl_endpoint", "余额接口", core.autodlEndpoint,
              "余额接口地址", false,
              left + width * 0.36f + gap, width * 0.34f, y);
    button("查询余额", left + width * 0.70f + gap * 2,
           86.0f * s, y + 1.0f * s, false, "cloud_balance");
    label(core.autodlBalance.c_str(), 12.5f * s, A(th->ink2),
          left + width * 0.70f + gap * 2 + 94.0f * s,
          y + 12.0f * s);
    y += rowH2 + 14.0f * s;

    // ---- 日志 ----
    label("云端日志", 13.0f * s, A(th->ink2), left, y);
    y += 24.0f * s;
    {
        ImVec2 mn(left, y), mx(right, y + 150.0f * s);
        FillRoundRect(dl, mn, mx, 10.0f * s, A(th->chipBg, 0.55f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        dl->PushClipRect(mn, mx, true);
        const float lineH = 17.0f * s;
        const int maxLines = (int)((150.0f * s - 16.0f * s) / lineH);
        const int total = (int)core.cloudLog.size();
        const int from = total > maxLines ? total - maxLines : 0;
        float ly = mn.y + 8.0f * s;
        if (total == 0)
            label("暂无日志。预设只预填默认值且不清空已填 SSH；"
                  "密码仅存会话内存。", 12.0f * s,
                  A(th->ink2, 0.88f), mn.x + 12.0f * s, ly);
        for (int i = from; i < total; ++i)
        {
            label(core.cloudLog[i].c_str(), 12.0f * s,
                  A(th->ink2), mn.x + 12.0f * s, ly);
            ly += lineH;
        }
        dl->PopClipRect();
        y += 150.0f * s + 14.0f * s;
    }

    // ---- 注意事项（红色，展开/收起，日志下面）----
    {
        ImVec2 mn(left, y), mx(right, y + 38.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover ? th->rowHover : th->chipBg, 0.55f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s,
                        A(Rgba(235, 120, 120, 0.5f)), 1.0f);
        TextCentered(dl, fn->uiBold, 13.5f * s, mn, mx,
                     A(Rgba(255, 82, 82, 1.0f)), "注意事项");
        if (hover && ImGui::IsMouseClicked(0))
            notesOpenState = !notesOpenState;
        y += 38.0f * s + 10.0f * s;
        if (notesOpenState && !core.cloudNotes.empty())
        {
            // 按宽度折行绘制（红色小字）
            const float maxW = width - 8.0f * s;
            std::string line;
            auto flush = [&]() {
                if (line.empty()) return;
                label(line.c_str(), 12.0f * s,
                      A(Rgba(255, 120, 120, 1.0f), 0.92f),
                      left + 4.0f * s, y);
                y += 17.0f * s;
                line.clear();
            };
            const std::string& text = core.cloudNotes;
            for (size_t i = 0; i < text.size();)
            {
                if (text[i] == '\n') { flush(); ++i; continue; }
                size_t len = 1;
                const unsigned char ch =
                    static_cast<unsigned char>(text[i]);
                if (ch >= 0xF0) len = 4;
                else if (ch >= 0xE0) len = 3;
                else if (ch >= 0xC0) len = 2;
                if (i + len > text.size()) len = text.size() - i;
                const std::string next =
                    line + text.substr(i, len);
                if (!line.empty() &&
                    Measure(fn->ui, 12.0f * s, next.c_str()).x >
                        maxW)
                {
                    flush();
                    line = text.substr(i, len);
                }
                else line = next;
                i += len;
            }
            flush();
            y += 6.0f * s;
        }
    }
    dl->PopClipRect();

    // ---- 主机密钥确认弹窗 ----
    if (!core.hostKeyHostname.empty())
    {
        ImVec2 mn(pMin.x + 60.0f * s, bodyTop + 60.0f * s);
        ImVec2 mx(pMax.x - 60.0f * s, bodyTop + 230.0f * s);
        FillRoundRect(dl, ImVec2(pMin.x, bodyTop),
                      ImVec2(pMax.x, bodyBot), 0,
                      A(Rgba(0, 0, 0, 0.45f)));
        FillRoundRectVGradient(dl, mn, mx, 14.0f * s,
                               A(th->glassTop), A(th->glassBot));
        FillRoundRect(dl, mn, mx, 14.0f * s,
                      A(th->night ? Rgba(10, 12, 16, 0.55f)
                                  : Rgba(255, 255, 255, 0.45f)));
        StrokeRoundRect(dl, mn, mx, 14.0f * s, A(th->glassLine),
                        1.0f);
        label("确认主机密钥", 15.0f * s, A(th->ink),
              mn.x + 18.0f * s, mn.y + 16.0f * s);
        label(("主机: " + core.hostKeyHostname).c_str(),
              12.5f * s, A(th->ink2), mn.x + 18.0f * s,
              mn.y + 46.0f * s);
        label(("密钥类型: " + core.hostKeyName).c_str(),
              12.5f * s, A(th->ink2), mn.x + 18.0f * s,
              mn.y + 68.0f * s);
        label(("指纹: " + core.hostKeyFingerprint).c_str(),
              12.5f * s, A(th->ink2), mn.x + 18.0f * s,
              mn.y + 90.0f * s);
        label("首次连接该主机，请核对指纹后确认信任。",
              12.5f * s, A(th->ink2, 0.88f), mn.x + 18.0f * s,
              mn.y + 112.0f * s);
        const float btnW = (mx.x - mn.x - 46.0f * s) * 0.5f;
        auto modalButton = [&](const char* text, float x,
                               bool primary, bool accept) {
            ImVec2 bmn(x, mx.y - 54.0f * s);
            ImVec2 bmx(x + btnW, mx.y - 16.0f * s);
            const bool hover = ImGui::IsMouseHoveringRect(bmn, bmx);
            FillRoundRect(dl, bmn, bmx, 10.0f * s,
                          A(primary ? th->accentB
                                    : (hover ? th->rowHover
                                             : th->chipBg)));
            TextCentered(dl, fn->uiBold, 13.0f * s, bmn, bmx,
                         A(primary ? (th->night
                                          ? Rgba(24, 28, 34, 1.0f)
                                          : Rgba(240, 244, 248, 1.0f))
                                   : th->ink),
                         text);
            if (hover && ImGui::IsMouseClicked(0))
                send("confirm_host_key",
                     accept ? "{\"accept\":true}"
                            : "{\"accept\":false}");
        };
        modalButton("拒绝", mn.x + 18.0f * s, false, false);
        modalButton("信任并连接", mn.x + 28.0f * s + btnW,
                    true, true);
    }
}

// 主页：项目介绍与作者版权
void UI::DrawHomeBody()
{
    const float left = pMin.x + padX;
    const float right = pMax.x - padX;
    dl->PushClipRect(ImVec2(pMin.x, bodyTop),
                     ImVec2(pMax.x, bodyBot), true);
    float y = bodyTop + 22.0f * s;
    auto label = [&](const char* text, float size, ImU32 col,
                     float x, float top, bool bold = false) {
        Text(dl, fn->home ? fn->home : (bold ? fn->uiBold : fn->ui), size, ImVec2(x, top),
             col, text);
    };
    // 作者头像（右上角，圆角）+ 下方社交图标（点击跳转）
    if (c->avatarTex)
    {
        const float av = 148.0f * s;
        const ImVec2 mn(right - av, y);
        const ImVec2 mx(right, y + av);
        dl->AddImageRounded(c->avatarTex, mn, mx, ImVec2(0, 0),
                            ImVec2(1, 1),
                            A(Rgba(255, 255, 255, 1.0f)),
                            20.0f * s);
        StrokeRoundRect(dl, mn, mx, 20.0f * s, A(th->glassLine),
                        1.0f);
        // 社交 / 资源站图标按钮（2x2，点击跳转）
        struct Social { const char* name; const char* url; int kind; };
        const Social socials[4] = {
            { "抖音", "https://v.douyin.com/xEVgxzOHbdQ/", 0 },
            { "B站", "https://space.bilibili.com/310791776", 1 },
            { "国内站", "https://ttj-x03.kicp.fun/", 2 },
            { "国外站", "https://ttj-x03.pages.dev/", 2 },
        };
        const float chipW = (av - 8.0f * s) * 0.5f;
        const float chipH = 36.0f * s;
        for (int i = 0; i < 4; ++i)
        {
            const int colI = i % 2, rowI = i / 2;
            ImVec2 cmn(right - av + colI * (chipW + 8.0f * s),
                       y + av + 10.0f * s + rowI * (chipH + 8.0f * s));
            ImVec2 cmx(cmn.x + chipW, cmn.y + chipH);
            const bool hover =
                ImGui::IsMouseHoveringRect(cmn, cmx);
            if (hover) ImGui::SetMouseCursor(ImGuiMouseCursor_Hand);
            FillRoundRect(dl, cmn, cmx, 10.0f * s,
                          A(hover ? th->rowHover : th->chipBg));
            StrokeRoundRect(dl, cmn, cmx, 10.0f * s,
                            A(th->hair), 1.0f);
            // 图标+文字整体居中
            const float textW = Measure(fn->home ? fn->home : fn->ui,
                                        13.0f * s, socials[i].name).x;
            const float groupW = 18.0f * s + 6.0f * s + textW;
            const ImVec2 ic(cmn.x + (chipW - groupW) * 0.5f + 9.0f * s,
                            (cmn.y + cmx.y) * 0.5f);
            const ImU32 col = A(th->ink);
            if (socials[i].kind == 0)
            {
                dl->AddCircle(ImVec2(ic.x - 2.0f * s, ic.y + 4.0f * s),
                              4.2f * s, col, 20, 1.6f * s);
                dl->AddLine(ImVec2(ic.x + 2.2f * s, ic.y + 4.0f * s),
                            ImVec2(ic.x + 2.2f * s, ic.y - 7.0f * s),
                            col, 1.6f * s);
                dl->AddBezierQuadratic(
                    ImVec2(ic.x + 2.2f * s, ic.y - 7.0f * s),
                    ImVec2(ic.x + 7.5f * s, ic.y - 6.0f * s),
                    ImVec2(ic.x + 7.0f * s, ic.y - 1.5f * s),
                    col, 1.6f * s, 12);
            }
            else if (socials[i].kind == 1)
            {
                const ImVec2 a(ic.x - 7.0f * s, ic.y - 3.0f * s);
                const ImVec2 b(ic.x + 7.0f * s, ic.y + 7.0f * s);
                dl->AddRect(a, b, col, 2.5f * s, 0, 1.6f * s);
                dl->AddLine(ImVec2(ic.x - 4.5f * s, ic.y - 7.5f * s),
                            ImVec2(ic.x - 1.0f * s, ic.y - 3.0f * s),
                            col, 1.6f * s);
                dl->AddLine(ImVec2(ic.x + 4.5f * s, ic.y - 7.5f * s),
                            ImVec2(ic.x + 1.0f * s, ic.y - 3.0f * s),
                            col, 1.6f * s);
                dl->AddCircleFilled(ImVec2(ic.x - 3.0f * s, ic.y + 1.5f * s),
                                    1.2f * s, col);
                dl->AddCircleFilled(ImVec2(ic.x + 3.0f * s, ic.y + 1.5f * s),
                                    1.2f * s, col);
            }
            else
            {
                // 资源站地球图标
                dl->AddCircle(ic, 7.0f * s, col, 24, 1.6f * s);
                dl->AddEllipse(ic, ImVec2(3.2f * s, 7.0f * s), col,
                               0.0f, 24, 1.3f * s);
                dl->AddLine(ImVec2(ic.x - 7.0f * s, ic.y),
                            ImVec2(ic.x + 7.0f * s, ic.y),
                            col, 1.3f * s);
            }
            label(socials[i].name, 13.0f * s, A(th->ink),
                  ic.x + 15.0f * s,
                  (cmn.y + cmx.y) * 0.5f - 8.5f * s, true);
            if (hover && ImGui::IsMouseClicked(0))
            {
#ifdef _WIN32
                ShellExecuteA(nullptr, "open", socials[i].url,
                              nullptr, nullptr, SW_SHOWNORMAL);
#endif
            }
        }
    }
    label("RVC Cloud", 34.0f * s, A(th->ink), left, y, true);
    y += 50.0f * s;
    label("云端显卡变声 · 本地手机变声", 15.0f * s,
          A(th->ink), left, y);
    y += 40.0f * s;
    const char* lines[] = {
        "云端模式：一键部署，把 RVC 推理放到「租用的云端显卡实例」上",
        "推理运行，本地只负责采集与播放；",
        "",
        "本地模式：两种使用模式",
        "『桥接（需要坐在电脑旁边）使用 ESP32 S3 或 ESP32 C5 刷好我",
        "提供好的固件，局域网连接好，本地变声设置好就可以使用了』",
        "『直连 使用 ESP32 S3 或 ESP32 C5 刷好我提供好的固件 + 模块",
        "麦克风，局域网连接到电脑，在一定范围内就可以正常使用了』",
    };
    for (const char* line : lines)
    {
        label(line, 13.5f * s, A(th->ink), left, y);
        y += 23.0f * s;
    }
    y += 14.0f * s;
    dl->AddLine(ImVec2(left, y), ImVec2(right, y), A(th->hair), 1.0f);
    y += 20.0f * s;
    struct Row { const char* k; const char* v; bool bold; };
    const Row rows[] = {
        { "作者", "桃桃瑾（TTJ_X）", true },
        { "界面技术", "C++ · Dear ImGui · Direct3D 11", false },
        { "版权", "© RVC Cloud · 保留所有权利", false },
    };
    for (const Row& row : rows)
    {
        label(row.k, 13.0f * s, A(th->ink2), left, y);
        label(row.v, row.bold ? 15.0f * s : 13.5f * s, A(th->ink),
              left + 64.0f * s, y - (row.bold ? 2.0f * s : 0.0f),
              row.bold);
        y += 27.0f * s;
    }
    dl->PopClipRect();
}

// 本地手机变声：桥接模式（直连下一步）
void UI::DrawLocalBody(bool bridge)
{
    const BridgeSnapshot& core = c->core;
    const float left = pMin.x + padX;
    const float right = pMax.x - padX;
    const float width = right - left;
    float y = bodyTop + 18.0f * s;
    auto label = [&](const char* text, float size, ImU32 col,
                     float x, float top) {
        Text(dl, fn->ui, size, ImVec2(x, top), col, text);
    };
    auto send = [&](const char* method, const std::string& params) {
        if (c->bridge) c->bridge->SendCommand(method, params);
    };
    auto jsonEscape = [](const std::string& in) {
        std::string out;
        for (char ch : in)
        {
            if (ch == '"' || ch == '\\') out += '\\';
            out += ch;
        }
        return out;
    };
    if (!bridge)
    {
        Text(dl, fn->uiBold, 20.0f * s, ImVec2(left, y), A(th->ink),
             "直连模式");
        y += 40.0f * s;
        label("手机直连本机 RVC 服务，功能开发中。", 13.5f * s,
              A(th->ink2), left, y);
        return;
    }
    if (!core.connected)
    {
        label("等待 Python 核心连接…", 14.0f * s, A(th->ink2), left, y);
        return;
    }
    // 状态条：ESP32 连接 / 局域网延迟 / 发送缓冲 / 丢块欠载
    {
        ImVec2 mn(left, y), mx(right, y + 46.0f * s);
        FillRoundRect(dl, mn, mx, 10.0f * s, A(th->chipBg, 0.55f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        label("ESP32 连接: 见桥接状态", 12.0f * s, A(th->ink2),
              mn.x + 14.0f * s, mn.y + 6.0f * s);
        char line[256];
        char rtt[32];
        if (core.bridgeAck && core.bridgeRttMs >= 0)
            snprintf(rtt, sizeof(rtt), "%.0f ms", core.bridgeRttMs);
        else
            snprintf(rtt, sizeof(rtt), "—");
        snprintf(line, sizeof(line),
                 "ESP32 连接  %s    局域网延迟  %s    发送缓冲  %s    "
                 "丢块 / 欠载  %lld",
                 core.bridgeRunning
                     ? (core.bridgeAck ? "已确认接收" : "发送中·未确认")
                     : "未启动",
                 rtt, core.bridgeRunning ? "10 ms/包" : "—",
                 core.bridgeSendErrors);
        Text(dl, fn->uiBold, 13.0f * s,
             ImVec2(mn.x + 14.0f * s, mn.y + 24.0f * s),
             A(core.bridgeRunning ? Rgba(61, 220, 132, 1.0f)
                                  : th->ink),
             line);
        y += 46.0f * s + 18.0f * s;
    }
    {
        float tx = left;
        auto part = [&](const char* t) {
            Text(dl, fn->uiBold, 16.0f * s, ImVec2(tx, y),
                 A(th->ink), t);
            tx += Measure(fn->uiBold, 16.0f * s, t).x;
        };
        auto arrow = [&]() {
            const float cy = y + 8.0f * s;
            const ImU32 col = A(th->ink2);
            dl->AddLine(ImVec2(tx + 6.0f * s, cy),
                        ImVec2(tx + 20.0f * s, cy), col, 1.8f * s);
            dl->AddLine(ImVec2(tx + 14.0f * s, cy - 5.0f * s),
                        ImVec2(tx + 20.0f * s, cy), col, 1.8f * s);
            dl->AddLine(ImVec2(tx + 14.0f * s, cy + 5.0f * s),
                        ImVec2(tx + 20.0f * s, cy), col, 1.8f * s);
            tx += 26.0f * s;
        };
        part("桥接模式（电脑音频");
        arrow();
        part("ESP32");
        arrow();
        part("手机 USB 麦克风）");
    }
    y += 34.0f * s;
    // 音频输出设备（仅 WASAPI，与 Qt 版一致）
    static bool menuOpen = false;
    static float menuScroll = 0.0f;
    static int menuFrame = -1;
    static float menuTop = 0.0f;
    // 与 Qt 版一致：输入+输出的 WASAPI 设备都列（Mix 等
    // 输入通道也要能选），按设备序号排序去重。
    std::vector<std::string> wasapi;
    for (const auto& list : {core.inputDevices, core.outputDevices})
        for (const auto& d : list)
            if (d.find("WASAPI") != std::string::npos &&
                std::find(wasapi.begin(), wasapi.end(), d) ==
                    wasapi.end())
                wasapi.push_back(d);
    std::sort(wasapi.begin(), wasapi.end(),
              [](const std::string& a, const std::string& b) {
                  auto idx = [](const std::string& v) {
                      return std::atoi(v.c_str() + 1);
                  };
                  return idx(a) < idx(b);
              });
    const std::string current =
        std::find(wasapi.begin(), wasapi.end(), core.bridgeDevice) !=
                wasapi.end()
            ? core.bridgeDevice
            : (wasapi.empty() ? std::string("没有可用的 WASAPI 输出设备")
                              : wasapi[0]);
    {
        ImVec2 mn(left, y), mx(right, y + 40.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover ? th->rowHover : th->chipBg, 0.8f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        label("音频输出设备", 11.0f * s, A(th->ink2),
              mn.x + 12.0f * s, mn.y + 4.0f * s);
        dl->PushClipRect(mn, ImVec2(mx.x - 8.0f * s, mx.y), true);
        label(current.c_str(), 12.5f * s, A(th->ink),
              mn.x + 12.0f * s, mn.y + 19.0f * s);
        dl->PopClipRect();
        if (hover && ImGui::IsMouseClicked(0) && !core.bridgeRunning)
        {
            menuOpen = !menuOpen;
            menuFrame = ImGui::GetFrameCount();
            menuTop = mx.y + 6.0f * s;
            if (menuOpen) send("refresh_devices", "{}");
        }
        y += 52.0f * s;
        // 菜单浮层在页面最后绘制，避免被下面控件盖住
    }
    // ESP32 地址（自动发现回填，可手改）
    static std::string ipEdit;
    static bool ipFocused = false;
    // 核心偶发空值不覆盖已显示的 IP，避免闪烁消失
    if (!ipFocused && !core.esp32Ip.empty()) ipEdit = core.esp32Ip;
    label("ESP32 地址", 12.5f * s, A(th->ink2), left, y + 10.0f * s);
    {
        ImVec2 mn(left + 104.0f * s, y), mx(right, y + 38.0f * s);
        const bool hover = ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(hover || ipFocused ? th->rowHover : th->chipBg,
                        0.8f));
        if (ipFocused)
            StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->accentB),
                            1.2f);
        label(ipEdit.empty() ? "ESP32 IP，如 192.168.1.50"
                             : ipEdit.c_str(),
              13.0f * s, A(ipEdit.empty() ? th->ink3 : th->ink),
              mn.x + 12.0f * s, mn.y + 11.0f * s);
        if (hover && ImGui::IsMouseClicked(0) && !core.bridgeRunning)
            ipFocused = true;
        if (ipFocused)
        {
            for (ImWchar ch : ImGui::GetIO().InputQueueCharacters)
                if (ch >= 0x20 && ch < 0x7F) ipEdit += (char)ch;
            if (ImGui::IsKeyPressed(ImGuiKey_Backspace) &&
                !ipEdit.empty())
                ipEdit.pop_back();
            if (ImGui::GetIO().KeyCtrl &&
                ImGui::IsKeyPressed(ImGuiKey_V))
                if (const char* clip = ImGui::GetClipboardText())
                    for (const char* p = clip; *p; ++p)
                        if ((*p >= '0' && *p <= '9') || *p == '.')
                            ipEdit += *p;
            auto commit = [&]() {
                send("set_esp32_ip", "{\"value\":\"" +
                                         jsonEscape(ipEdit) + "\"}");
                ipFocused = false;
            };
            if (ImGui::IsKeyPressed(ImGuiKey_Enter) ||
                ImGui::IsKeyPressed(ImGuiKey_KeypadEnter))
                commit();
            else if (ImGui::IsKeyPressed(ImGuiKey_Escape))
                ipFocused = false;
            else if (ImGui::IsMouseClicked(0) && !hover)
                commit();
        }
        y += 50.0f * s;
    }
    if (!core.lastError.empty())
        label(core.lastError.c_str(), 13.0f * s,
              A(Rgba(220, 38, 38, 1.0f)), left, y);
    else
        label(core.bridgeStatus.c_str(), 13.0f * s, A(th->ink2), left, y);
    y += 30.0f * s;
    // 开始 / 停止
    auto button = [&](const char* text, float x, float w, bool primary,
                      bool enabled, const char* method,
                      const std::string& params) {
        ImVec2 mn(x, y), mx(x + w, y + 42.0f * s);
        const bool hover = enabled &&
                           ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 10.0f * s,
                      A(!enabled ? th->chipBg
                                 : primary ? th->accentB
                                           : (hover ? th->rowHover
                                                    : th->chipBg),
                        enabled ? 1.0f : 0.5f));
        StrokeRoundRect(dl, mn, mx, 10.0f * s, A(th->hair), 1.0f);
        TextCentered(dl, fn->uiBold, 14.0f * s, mn, mx,
                     A(primary && enabled
                           ? (th->night ? Rgba(24, 28, 34, 1.0f)
                                        : Rgba(240, 244, 248, 1.0f))
                           : th->ink,
                       enabled ? 1.0f : 0.45f),
                     text);
        if (hover && ImGui::IsMouseClicked(0)) send(method, params);
    };
    {
        ImVec2 mn(left, y), mx(right, y + 42.0f * s);
        const bool enabled = core.bridgeRunning || !core.streaming;
        const bool hover = enabled &&
                           ImGui::IsMouseHoveringRect(mn, mx);
        FillRoundRect(dl, mn, mx, 12.0f * s,
                      A(core.bridgeRunning
                            ? Rgba(220, 38, 38, 1.0f)
                            : th->accentB,
                        enabled ? 1.0f : 0.45f));
        const char* text = core.bridgeRunning ? "停止桥接" : "开始桥接";
        const float textW =
            Measure(fn->uiBold, 15.0f * s, text).x;
        const float groupW = 16.0f * s + 10.0f * s + textW;
        const float gx = (mn.x + mx.x - groupW) * 0.5f;
        const float cy = (mn.y + mx.y) * 0.5f;
        const ImU32 fg = A(core.bridgeRunning
                               ? Rgba(255, 255, 255, 1.0f)
                               : (th->night ? Rgba(24, 28, 34, 1.0f)
                                            : Rgba(240, 244, 248, 1.0f)),
                           enabled ? 1.0f : 0.5f);
        if (core.bridgeRunning)
        {
            FillRoundRect(dl, ImVec2(gx, cy - 6.0f * s),
                          ImVec2(gx + 12.0f * s, cy + 6.0f * s),
                          3.0f * s, fg);
        }
        else
        {
            dl->AddTriangleFilled(
                ImVec2(gx + 1.0f * s, cy - 7.0f * s),
                ImVec2(gx + 1.0f * s, cy + 7.0f * s),
                ImVec2(gx + 13.0f * s, cy), fg);
        }
        Text(dl, fn->uiBold, 15.0f * s,
             ImVec2(gx + 26.0f * s,
                    cy - Measure(fn->uiBold, 15.0f * s, text).y *
                             0.5f),
             fg, text);
        if (hover && ImGui::IsMouseClicked(0))
        {
            if (core.bridgeRunning)
                send("stop_bridge", "{}");
            else
                send("start_bridge",
                     "{\"ip\":\"" + jsonEscape(ipEdit) +
                         "\",\"device\":\"" + jsonEscape(current) +
                         "\"}");
        }
    }
    y += 58.0f * s;
    if (menuOpen)
    {
        const float itemH = 34.0f * s;
        const float menuH = fminf(
            (float)wasapi.size() * itemH + 8.0f * s,
            fmaxf(80.0f * s, bodyBot - menuTop - 8.0f * s));
        ImVec2 mmn(left, menuTop), mmx(right, menuTop + menuH);
        FillRoundRectVGradient(dl, mmn, mmx, 14.0f * s,
                               A(th->glassTop), A(th->glassBot));
        FillRoundRect(dl, mmn, mmx, 14.0f * s,
                      A(th->night ? Rgba(10, 12, 16, 0.42f)
                                  : Rgba(255, 255, 255, 0.30f)));
        StrokeRoundRect(dl, mmn, mmx, 14.0f * s, A(th->glassLine),
                        1.0f);
        if (ImGui::IsMouseHoveringRect(mmn, mmx))
            menuScroll -= ImGui::GetIO().MouseWheel * 40.0f * s;
        const float maxScroll = fmaxf(
            0.0f, (float)wasapi.size() * itemH + 8.0f * s - menuH);
        menuScroll = fmaxf(0.0f, fminf(menuScroll, maxScroll));
        dl->PushClipRect(mmn, mmx, true);
        float iy = mmn.y + 4.0f * s - menuScroll;
        for (const auto& d : wasapi)
        {
            ImVec2 imn(mmn.x + 4.0f * s, iy),
                   imx(mmx.x - 4.0f * s, iy + itemH);
            const bool ih = ImGui::IsMouseHoveringRect(imn, imx);
            if (ih || d == current)
                FillRoundRect(dl, imn, imx, 8.0f * s,
                              A(th->rowHover));
            dl->PushClipRect(imn, imx, true);
            label(d.c_str(), 12.5f * s, A(th->ink),
                  imn.x + 10.0f * s, iy + 9.0f * s);
            dl->PopClipRect();
            if (ih && ImGui::IsMouseClicked(0) &&
                menuFrame != ImGui::GetFrameCount())
            {
                send("set_device",
                     "{\"kind\":\"bridge\",\"label\":\"" +
                         jsonEscape(d) + "\"}");
                menuOpen = false;
            }
            iy += itemH;
        }
        dl->PopClipRect();
        if (ImGui::IsMouseClicked(0) &&
            !ImGui::IsMouseHoveringRect(mmn, mmx) &&
            menuFrame != ImGui::GetFrameCount())
            menuOpen = false;
        (void)menuH;  // 浮层菜单，不挤下面内容
    }

    if (core.bridgeRunning)
        label("桥接运行中：云端变声已暂时锁定，停止桥接后恢复。",
              12.0f * s, A(th->ink2), left, y);
    else if (core.streaming)
        label("云端变声运行中：先停止变声才能开始桥接。",
              12.0f * s, A(th->ink2), left, y);
}

void UI::DrawBody()
{
    if (s <= 0 || bodyH <= 0) return;
    if (st->section == S_RVC || st->section == S_PARAMS ||
        st->section == S_CLOUD || st->section == S_HOME ||
        st->section == S_BRIDGE || st->section == S_DIRECT)
    {
        // 自研页切换动画：与原有页同一套（动效页开关/时长/弹性曲线，
        // 以 sectionT 为基准，EaseRise/EaseSpring + 8px 上浮淡入）
        const bool animate = st->rows[S_MOTION][0].b &&
                             !st->reduceMotion;
        const float dur = fmaxf(0.08f,
                                st->rows[S_MOTION][4].f * 0.001f);
        const float t = animate
            ? (float)((c->now - st->sectionT) - 0.02) / dur
            : 1.0f;
        const float ease = animate
            ? (st->rows[S_MOTION][1].b ? EaseSpring(t)
                                       : EaseRise(t))
            : 1.0f;
        const float savedTop = bodyTop;
        const float savedGa = ga;
        ga = savedGa * fmaxf(0.0f, fminf(1.0f, ease));
        bodyTop += (1.0f - ease) * 8.0f * s;
        if (st->section == S_RVC) DrawRvcBody();
        else if (st->section == S_PARAMS) DrawParamsBody();
        else if (st->section == S_CLOUD) DrawCloudBody();
        else if (st->section == S_HOME) DrawHomeBody();
        else DrawLocalBody(st->section == S_BRIDGE);
        bodyTop = savedTop;
        ga = savedGa;
        return;
    }
    const int rowCount = kSections[st->section].RowCount();
    const int slots = st->section == S_GENERAL ? 7 : rowCount;
    const float density = (st->rows[S_LAYOUT][0].b ? 0.80f : 1.0f) * st->rows[S_LAYOUT][3].f / 44;
    const float textHeight = (st->nameSize + 12) * 1.34f + st->lineGap + 5;
    rowH = fmaxf(textHeight * s, fmaxf(56 * s, (bodyH - 12 * s) / slots) * density);
    const float content = rowH * rowCount + 12 * s;
    const float limit = fmaxf(0, (content - bodyH) / s);
    const ImVec2 lo(pMin.x, bodyTop), hi(pMax.x, bodyBot);
    ImGui::PushClipRect(lo, hi, true);
    dl->PushClipRect(lo, hi, true);
    float& offset = st->scroll[st->section];
    float& target = st->scrollTarget[st->section];
    const auto& io = ImGui::GetIO();
    if (ImGui::IsMouseHoveringRect(lo, hi) && !io.MouseDown[0])
        target -= io.MouseWheel * (rowH / s) * 1.25f;
    target = fmaxf(0, fminf(target, limit));
    offset = fmaxf(0, fminf(offset, limit));
    offset = st->reduceMotion ? target : Approach(offset, target, 22, c->dt);
    if (fabsf(offset - target) < 0.05f) offset = target;
    if (limit > 0 && bodyH > 24 * s)
    {
        const float trackTop = bodyTop + 5 * s, trackH = bodyH - 10 * s;
        const float thumbH = fminf(trackH, fmaxf(20 * s, trackH * bodyH / content));
        const float travel = trackH - thumbH, x = pMax.x - 8 * s;
        float y = trackTop + travel * offset / limit;
        ImGui::SetCursorScreenPos(ImVec2(x - 5 * s, trackTop));
        ImGui::InvisibleButton("##settings-scroll", ImVec2(10 * s, trackH));
        if (ImGui::IsItemActivated())
            st->scrollGrab = io.MousePos.y >= y && io.MousePos.y < y + thumbH ? io.MousePos.y - y : thumbH * 0.5f;
        if (ImGui::IsItemActive() && travel > 0)
        {
            offset = target = limit * Saturate((io.MousePos.y - trackTop - st->scrollGrab) / travel);
            y = trackTop + travel * offset / limit;
        }
        FillRoundRect(dl, ImVec2(x - 1.5f * s, y), ImVec2(x + 1.5f * s, y + thumbH),
                      1.5f * s, A(th->ink3, ImGui::IsItemHovered() || ImGui::IsItemActive() ? 0.85f : 0.46f));
    }
    const float rowsTop = bodyTop + 6 * s + fmaxf(0, bodyH - content) * 0.5f - offset * s;
    for (int ri = 0; ri < rowCount; ++ri)
        Row(st->section, ri, rowsTop + rowH * ri);
    dl->PopClipRect();
    ImGui::PopClipRect();
}

// ------------------------------------------------------------------ 页脚
void UI::DrawFoot()
{
    float top = pMax.y - footH;
    dl->AddRectFilled(ImVec2(pMin.x, top), pMax, A(th->footBg), radius,
                      ImDrawFlags_RoundCornersBottom);
    dl->AddLine(ImVec2(pMin.x, top), ImVec2(pMax.x, top), A(th->hair), 1.0f);

    const float size = st->rows[S_DATA][3].f * s;
    if (st->rows[S_DATA][1].b)
    {
        // 个人主页 / 资源网站链接，点击打开浏览器
        struct Link { const char* text; const char* url; bool bold; };
        const Link links[] = {
            { "桃桃瑾·个人主页：", nullptr, false },
            { "抖音", "https://v.douyin.com/xEVgxzOHbdQ/", true },
            { " / ", nullptr, false },
            { "B站", "https://space.bilibili.com/310791776", true },
            { "，资源网站：", nullptr, false },
            { "国内", "https://ttj-x03.kicp.fun/", true },
            { " / ", nullptr, false },
            { "国外", "https://ttj-x03.pages.dev/", true },
        };
        float x = pMin.x + padX;
        const float y = top + (footH - size * 1.34f) * 0.5f;
        for (const Link& link : links)
        {
            const ImVec2 extent = Measure(
                link.bold ? fn->uiBold : fn->ui, size, link.text);
            const bool hover = link.url &&
                ImGui::IsMouseHoveringRect(
                    ImVec2(x - 3.0f * s, top),
                    ImVec2(x + extent.x + 3.0f * s, top + footH));
            if (hover) ImGui::SetMouseCursor(ImGuiMouseCursor_Hand);
            Text(dl, link.bold ? fn->uiBold : fn->ui, size,
                 ImVec2(x, y),
                 A(hover ? th->accentB : th->ink2), link.text);
            if (hover)
                dl->AddLine(ImVec2(x, y + extent.y),
                            ImVec2(x + extent.x, y + extent.y),
                            A(th->accentB), 1.0f);
            if (hover && ImGui::IsMouseClicked(0))
            {
#ifdef _WIN32
                ShellExecuteA(nullptr, "open", link.url, nullptr,
                              nullptr, SW_SHOWNORMAL);
#endif
            }
            x += extent.x;
        }
    }

    // 右侧：Python 核心桥接状态（功能状态，不受“底部提示语”开关影响）
    {
        // 页脚状态按页面：主页/UI 设置只显示核心连接，
        // 云端页显示云端状态，本地页显示本地状态
        std::string labelText;
        if (!c->core.connected)
            labelText = "核心未连接（等待 Python）";
        else if (st->railMode == RailMode::Cloud ||
                 st->railMode == RailMode::Local)
            labelText = c->core.summary;
        else
            labelText = "核心已连接";
        const char* label = labelText.c_str();
        const ImVec2 extent = Measure(fn->ui, size, label);
        const float dotR = 3.5f * s;
        const float right = pMax.x - padX;
        const ImVec2 pos(right - extent.x, top + (footH - extent.y) * 0.5f);
        const ImVec2 dot(pos.x - dotR - 7.0f * s, top + footH * 0.5f);
        const ImU32 dotCol = c->core.connected ? Rgba(74, 222, 128, 1.0f)
                                              : Rgba(248, 113, 113, 0.9f);
        dl->AddCircleFilled(dot, dotR, A(dotCol), 24);
        Text(dl, fn->ui, size, pos, A(th->ink2), label);
        // CUDA Graph / 图预热 / 精度规则：云端相关状态，
        // 只在云端子栏显示，本地桥接页不显示
        if (c->core.connected && st->railMode == RailMode::Cloud)
        {
            const BridgeSnapshot& core = c->core;
            struct AccelItem { std::string text; bool ok; };
            std::string precisionText = "精度规则 未检测";
            bool precisionOk = false;
            if (core.accelDetected)
            {
                const char* name =
                    core.precision == "fp16" ? "FP16"
                    : core.precision == "fp32" ? "FP32"
                    : core.precision == "cpu" ? "CPU" : "未检测";
                precisionText = std::string("精度规则 ") + name +
                                " (" + core.accelPrecisionMode + ")";
                precisionOk = (core.precision == "fp16" ||
                               core.precision == "fp32") &&
                              core.precisionOk;
            }
            const AccelItem items[3] = {
                { core.accelDetected
                      ? (core.cudaGraph ? "CUDA Graph 已启用"
                                        : "CUDA Graph 未启用")
                      : "CUDA Graph 未检测",
                  core.accelDetected && core.cudaGraph },
                { core.accelDetected
                      ? (core.prewarm ? "图预热 已完成"
                         : core.accelModelLoaded ? "图预热 未完成"
                                                 : "图预热 等待选模型")
                      : "图预热 未检测",
                  core.accelDetected && core.prewarm },
                { precisionText, precisionOk },
            };
            float x = dot.x - 14.0f * s;
            for (int i = 2; i >= 0; --i)
            {
                const ImVec2 ext = Measure(fn->ui, size,
                                           items[i].text.c_str());
                x -= ext.x;
                Text(dl, fn->ui, size, ImVec2(x, pos.y),
                     A(items[i].ok ? Rgba(61, 220, 132, 1.0f)
                                   : Rgba(255, 82, 82, 1.0f)),
                     items[i].text.c_str());
                x -= 12.0f * s;
            }
        }
    }
}

// ------------------------------------------------------------------ 波纹
void UI::DrawRipples()
{
    for (int i = 0; i < 8; ++i)
    {
        Ripple& rp = st->ripples[i];
        if (!rp.used) continue;
        float t = ((float)c->now - rp.start) / 0.62f;
        if (t < 0.0f || t > 1.0f) { rp.used = false; continue; }
        dl->PushClipRect(rp.mn, rp.mx, true);
        wg::Ripple(dl, rp.pos, rp.mn, rp.mx, t, *th);
        dl->PopClipRect();
    }
}

// ------------------------------------------------------------------ 提示
void UI::DrawTooltip()
{
    if (hoverRail != st->hintCandidate)
    {
        st->hintCandidate = hoverRail;
        st->hintSince = c->now;
    }
    const bool animate = st->rows[S_MOTION][0].b && !st->reduceMotion;
    for (int i = 0; i < kRailButtonCount; ++i)
    {
        auto& hint = st->railHints[i];
        const bool over = i == hoverRail;
        if (over) hint.lastHover = c->now;
        if (!animate) hint.progress = over ? 1.0f : 0.0f;
        else if (over && (hint.progress > 0.0f || c->now - st->hintSince >= 0.055))
            hint.progress = Saturate(hint.progress + c->dt / 0.14f);
        else if (!over && c->now - hint.lastHover >= 0.065)
            hint.progress = Saturate(hint.progress - c->dt / 0.18f);
    }

    auto drawHint = [&](int button)
    {
        const float t = st->railHints[button].progress;
        if (t <= 0.0f) return;
        const float a = t * t * (3.0f - 2.0f * t);
        const ImVec2 b0 = railBtnMin[button], b1 = railBtnMax[button];
        const char* themeLabel = th->night ? "切换到浅色主题" : "切换到深色主题";
        if (c->themeSwitchSeconds > 0.0f) themeLabel = "主题切换中";
        const char* moveLabel = railHoriz ? (dock == RailEdge::Top ? "移到底部" : "移到顶部")
                                          : (dock == RailEdge::Left ? "移到右侧" : "移到左侧");
        const char* raw = railLabels[button];
        if (!raw || !raw[0]) return;
        const std::string rawStr = raw;
        const char* label = rawStr == "切换主题" ? themeLabel :
                            rawStr == "移动图标栏" ? moveLabel : raw;
        const float fs = 12.0f * s;
        const float w = Measure(fn->ui, fs, label).x + 20.0f * s;
        const float h = 30.0f * s;
        const float gap = (6.0f + 3.0f * a) * s;
        float x = (b0.x + b1.x - w) * 0.5f, y = (b0.y + b1.y - h) * 0.5f;
        switch (dock)
        {
        case RailEdge::Left:   x = rMax.x + gap; break;
        case RailEdge::Right:  x = rMin.x - gap - w; break;
        case RailEdge::Top:    y = rMax.y + gap; break;
        case RailEdge::Bottom: y = rMin.y - gap - h; break;
        }
        const float edge = 3.0f * s;
        x = fmaxf(edge, fminf(x, scr.x - w - edge));
        y = fmaxf(edge, fminf(y, scr.y - h - edge));
        const ImVec2 mn(x, y), mx(x + w, y + h);
        const float r = 8.0f * s;
        const ImU32 bg = th->night ? Rgba(40, 43, 49, 0.98f) : Rgba(252, 253, 254, 0.98f);
        c->shape.hints[button] = PixelBounds(mn, mx, r);
        FillRoundRect(dl, mn, mx, r, A(bg, a));
        StrokeRoundRect(dl, mn, mx, r, A(th->railLine, a), 1.0f);
        TextCentered(dl, fn->ui, fs, mn, mx, A(th->ink, a), label);
    };
    // 离开的提示留在各自图标旁淡出；当前提示最后绘制。
    for (int i = 0; i < kRailButtonCount; ++i)
        if (i != hoverRail) drawHint(i);
    if (hoverRail >= 0) drawHint(hoverRail);
}

// ------------------------------------------------------------------ 快捷键
void UI::HandleKeys()
{
    ImGuiIO& io = ImGui::GetIO();

    if (io.KeyCtrl && io.KeyShift)
    {
        if (ImGui::IsKeyPressed(ImGuiKey_T, false))
        {
            c->RequestThemeSwitch();
            return;
        }
        if (ImGui::IsKeyPressed(ImGuiKey_S, false))
        {
            st->snowOn = !st->snowOn;
            st->rows[S_LOOK][2].b = st->snowOn;
            st->rows[S_LOOK][2].knob = st->snowOn ? 1.0f : 0.0f;
            return;
        }
        if (ImGui::IsKeyPressed(ImGuiKey_R, false))
        {
            st->glassOpacity = 58.0f;
            st->blurRadius   = kDefaultBlurRadius;
            st->rowPad       = 30.0f;
            st->radius       = 22.0f;
            st->nameSize     = 15.0f;
            st->nameWeight   = 400.0f;
            st->lineGap      = 3.0f;
            st->uiScale      = 100.0f;
            st->verticalEdge = RailEdge::Left;
            st->horizontalEdge = RailEdge::Top;
            st->snowDensity  = 45.0f;
            st->snowSpeed    = 18.0f;
            for (int si = 0; si < kSectionCount; ++si)
            {
                st->scroll[si] = st->scrollTarget[si] = 0;
                for (int ri = 0; ri < kSections[si].RowCount(); ++ri)
                {
                    const RowDef& df = kSections[si].rows[ri];
                    st->rows[si][ri].f = df.f;
                    st->rows[si][ri].slider = {df.f, df.f};
                    st->rows[si][ri].b = df.b;
                    st->rows[si][ri].knob = df.b ? 1.0f : 0.0f;
                }
            }
            st->snowOn = true;
            st->reduceMotion = false;
            return;
        }
    }

    if (!st->rows[S_KEYS][0].b) return;

    // Tab/方向键只在当前图标栏形态的页面之间循环
    auto cycle = [&](int dir) {
        RailItem items[kRailButtonCount];
        const int n = BuildRailItems(st->railMode, items);
        int pages[kRailButtonCount], m = 0, cur = 0;
        for (int i = 0; i < n; ++i)
            if (items[i].action == 0)
            {
                if (items[i].section == st->section) cur = m;
                pages[m++] = items[i].section;
            }
        if (m > 0) SelectSection(pages[(cur + dir + m) % m]);
    };
    if (ImGui::IsKeyPressed(ImGuiKey_RightArrow, false) ||
        ImGui::IsKeyPressed(ImGuiKey_Tab, false))
        cycle(1);
    if (ImGui::IsKeyPressed(ImGuiKey_LeftArrow, false))
        cycle(-1);
    if (ImGui::IsKeyPressed(ImGuiKey_Escape, false))
    {
        requestQuit = true;
    }
}

// ------------------------------------------------------------------ 主流程
void UI::Run()
{
    dl = c->dl;
    th = &c->theme;
    fn = &c->fonts;
    st = c->st;

    // 快捷键已按需求移除，避免与系统快捷键冲突
    Layout();
    UpdateTilt();
    UpdateHoverLight();

    // 雪花：尺寸 / 密度变化时重建，每帧推进
    if (c->snow)
    {
        c->snow->Resize(pMax.x - pMin.x, pMax.y - pMin.y);
        c->snow->SetDensity(st->snowDensity);
        c->snow->Update(c->dt, st->snowSpeed, st->reduceMotion || !st->snowOn);
    }

    DrawRail();
    dl = ImGui::GetBackgroundDrawList();
    DrawPanel();
    DrawHead();
    auto& io = ImGui::GetIO();
    const ImVec2 screenMouse = io.MousePos;
    if (ImGui::IsMousePosValid(&screenMouse)) io.MousePos = c->shape.Map(screenMouse, true);
    DrawBody();
    io.MousePos = screenMouse;
    DrawFoot();
    dl = c->dl;
    DrawRipples();
    if (st->perfNotice != 0)
    {
        const float w = 420.0f * s, h = 118.0f * s;
        const ImVec2 mn((c->screen.x - w) * 0.5f, (c->screen.y - h) * 0.5f);
        const ImVec2 mx(mn.x + w, mn.y + h);
        dl->AddRectFilled(mn, mx, A(th->night ? Rgba(24, 28, 38, 0.96f) : Rgba(245, 247, 250, 0.96f)), 18.0f * s);
        StrokeRoundRect(dl, mn, mx, 18.0f * s, A(th->glassLine), 1.0f);
        Text(dl, fn->ui, 15.0f * s, ImVec2(mn.x + 22.0f * s, mn.y + 18.0f * s),
             A(th->ink), st->perfNotice == 1 ? "已开启性能模式" : "完整特效已开启");
        Text(dl, fn->ui, 13.0f * s, ImVec2(mn.x + 22.0f * s, mn.y + 46.0f * s),
             A(th->ink2), st->perfNotice == 1
                 ? "检测到当前电脑配置较低，已自动开启性能模式。"
                 : "完整 UI 特效会占用较多 CPU 和 GPU 资源。");
        Text(dl, fn->ui, 13.0f * s, ImVec2(mn.x + 22.0f * s, mn.y + 66.0f * s),
             A(th->ink2), st->perfNotice == 1
                 ? "想体验完整效果：UI 个性化设置 - 通用 - 关闭性能模式"
                 : "想更流畅省电：UI 个性化设置 - 通用 - 打开性能模式");
        const ImVec2 bmn(mx.x - 104.0f * s, mx.y - 42.0f * s);
        const ImVec2 bmx(mx.x - 20.0f * s, mx.y - 14.0f * s);
        dl->AddRectFilled(bmn, bmx, A(th->accent), 10.0f * s);
        const ImVec2 ext = Measure(fn->ui, 13.5f * s, "知道了");
        Text(dl, fn->ui, 13.5f * s,
             ImVec2((bmn.x + bmx.x - ext.x) * 0.5f,
                    (bmn.y + bmx.y - ext.y) * 0.5f),
             A(th->accentInk), "知道了");
        if (ImGui::IsMouseClicked(0) &&
            ImGui::IsMouseHoveringRect(bmn, bmx))
            st->perfNotice = 0;
    }
    DrawTooltip();
}

} // namespace

bool DrawFrame(FrameCtx& ctx)
{
    UI ui;
    ui.c = &ctx;
    ui.Run();
    return ui.requestQuit;
}

} // namespace panel
