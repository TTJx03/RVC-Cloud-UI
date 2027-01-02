// ============================================================================
//  sections.h — 面板数据模型
//  行的四种类型：Toggle / Slider / Key（键帽）/ Meta（文本值）
// ============================================================================
#pragma once

#include "icons.h"

namespace panel {

enum GeneralRow
{
    G_PERF, G_FPS, G_BLUR, G_TILT, G_SYSTEM_THEME, G_CENTER,
    G_REMEMBER_POSITION, G_OPACITY, G_SCALE, G_BLUR_RADIUS,
    G_TILT_STRENGTH, kGeneralRows
};
inline constexpr int kMaxSectionRows = kGeneralRows;
inline constexpr float kDefaultBlurRadius = 54.0f;

enum SectionIdx
{
    S_RVC, S_PARAMS, S_CLOUD, S_GENERAL, S_LOOK, S_MOTION, S_LAYOUT, S_TYPE, S_DATA, S_KEYS,
    S_ABOUT, S_HOME, S_BRIDGE, S_DIRECT, kSectionCount
};

enum class RowKind
{
    Toggle,
    Slider,
    Key,
    Meta
};

// 行绑定的全局状态（对应 HTML 里的 ref 字段）
enum class Ref
{
    None,
    SnowOn,
    SnowDensity,
    SnowSpeed,
    ReduceMotion,
    PerfMode,
    FpsCap,
    GlassOpacity,
    BlurRadius,
    RowPad,
    Radius,
    NameSize,
    NameWeight,
    LineGap,
    UiScale
};

enum class OutFmt
{
    Raw,
    Percent,
    Px,
    Ms,
    PxPerSec,
    Sec,
    Fps
};

struct RowDef
{
    RowKind     kind  = RowKind::Toggle;
    const char* name  = "";
    const char* desc  = "";
    bool        b     = false;      // Toggle 初值
    float       f     = 0.0f;       // Slider 初值
    float       min   = 0.0f;
    float       max   = 100.0f;
    float       step  = 1.0f;
    Ref         ref   = Ref::None;
    OutFmt      fmt   = OutFmt::Raw;
    const char* meta  = nullptr;    // Meta 显示值
    bool        metaBold = false;
    const char* keys[3] = { nullptr, nullptr, nullptr };
    int         keyCount = 0;
};

struct SectionDef
{
    const char* id    = "";
    const char* label = "";         // 图标提示
    const char* title = "";
    const char* sub   = "";
    IconId      icon  = IconId::General;
    RowDef      rows[kMaxSectionRows];

    int RowCount() const
    {
        int n = 0;
        while (n < kMaxSectionRows && rows[n].name[0]) ++n;
        return n;
    }
};

extern const SectionDef kSections[];

// 把滑杆数值格式化成右侧胶囊里的文本
void FormatValue(const RowDef& row, float v, char* out, int outSize);

} // namespace panel
