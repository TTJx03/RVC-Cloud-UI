// ============================================================================
//  state.h — 运行时状态
// ============================================================================
#pragma once

#include "imgui.h"
#include "sections.h"

namespace panel {

enum class RailEdge { Left, Right, Top, Bottom };
// 图标栏条目数随形态变化（主层/云端/本地/UI），最多 13 个。
inline constexpr int kRailButtonCount = 16;
// 图标栏形态：0 主层，1 云端，2 本地，3 UI 个性化
enum class RailMode { Main, Cloud, Local, Ui };

// 点击波纹
struct Ripple
{
    ImVec2 pos   = ImVec2(0, 0);
    ImVec2 mn    = ImVec2(0, 0);
    ImVec2 mx    = ImVec2(0, 0);
    float  start = -100.0f;
    bool   used  = false;
};

struct SliderTransition
{
    float from = 0.0f;
    float target = 0.0f;
    double started = 0.0;

    float Sample(float value, double time, bool animate);
};

// 每一行的运行时数据
struct RowRuntime
{
    bool  b     = false;
    float f     = 0.0f;
    SliderTransition slider;
    float knob  = 0.0f;    // 开关滑块位置 0..1
    float knobVel = 0.0f;  // 弹簧速度
    float hover = 0.0f;    // 行悬停底色
    float pop   = 0.0f;    // 数值胶囊弹跳
    float press = 0.0f;    // 开关按下（滑块变宽）
    ImVec2 rippleOffset{};
    double rippleTime = -1.0;
};

struct UiState
{
    // ---- 绑定全局状态（对应 HTML 里 state 对象） ----
    bool  snowOn        = true;
    bool  perfMode      = false;  // 性能模式：关倾斜/雪花/模糊
    int   perfNotice    = 0;      // 首次提示：1 低配已开性能 2 高配完整特效
    float fpsCap        = 240.0f; // 帧率上限，240=无上限（垂直同步）
    bool  reduceMotion  = false;
    float snowDensity   = 45.0f;
    float snowSpeed     = 18.0f;
    float glassOpacity  = 58.0f;
    float blurRadius    = 54.0f;
    float rowPad        = 30.0f;
    float radius        = 22.0f;
    float nameSize      = 15.0f;
    float nameWeight    = 400.0f;
    float lineGap       = 3.0f;
    float uiScale       = 100.0f;
    float displayedScale = 100.0f;

    // ---- 界面状态 ----
    bool   night      = true;
    int    section    = S_HOME;
    RailMode railMode = RailMode::Main;
    double railModeT  = 0.0;   // 图标栏形态切换动画基准
    float  railLength = 0.0f;  // 图标栏当前长度（动画伸缩，0=未初始化）
    double now        = 0.0;
    double appStart   = 0.0;
    double sectionT   = 0.0;   // 当前分组开始时间（行入场动画基准）
    bool   visible    = true;

    RowRuntime rows[kSectionCount][kMaxSectionRows];
    RailEdge   verticalEdge = RailEdge::Left, horizontalEdge = RailEdge::Top;
    RailEdge   previousEdge = RailEdge::Left;
    float      railHover[kRailButtonCount] = {};
    float      railPop[kSectionCount]       = {};
    struct RailHint
    {
        float progress = 0.0f;
        double lastHover = -1.0;
    };
    RailHint   railHints[kRailButtonCount] = {};
    int        hintCandidate = -1;
    double     hintSince = 0.0;
    ImVec2     lightPos = ImVec2(0, 0);
    float      lightAlpha = 0.0f;
    ImVec2     tilt{};
    float      scroll[kSectionCount]{}, scrollTarget[kSectionCount]{};
    float      scrollGrab = 0.0f;
    Ripple     ripples[8];

    void  Init(double t);
    float RefFloat(Ref r, int si, int ri);
    bool  RefBool(Ref r, int si, int ri);
    void  SetRefFloat(Ref r, float v);
    void  SetRefBool(Ref r, bool v);
    void  SpawnRipple(ImVec2 pos, ImVec2 mn, ImVec2 mx);
};

} // namespace panel
