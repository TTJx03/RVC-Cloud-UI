// ============================================================================
//  icons.h — 左侧图标栏的矢量图标
//  原 HTML 用内联 SVG（24x24，stroke 1.6，round cap/join），这里用 ImGui
//  的路径描边逐条还原，缩放后依然锐利。
// ============================================================================
#pragma once

#include "imgui.h"

namespace panel {

enum class IconId
{
    Mic,       // 麦克风（变声页）
    Sliders,   // 参数滑杆（参数页，PanelUI 风格新设计）
    Cloud,     // 云朵（云端页，PanelUI 风格新设计）
    General,   // 房子
    Look,      // 半明半暗的圆
    Motion,    // 闪电
    Layout,    // 四宫格
    Type,      // T + A
    Data,      // 柱状图
    Keys,      // 键盘
    About,     // 信息圆
    Sun,       // 切换到浅色
    Moon,      // 切换到深色
    ArrowsHorizontal,
    ArrowsVertical,
    Phone,     // 手机（本地手机变声，PanelUI 风格新设计）
    Back,      // 返回箭头（子图标栏）
    Palette,   // UI 个性化（调色盘，PanelUI 风格新设计）
    Gear,      // 通用设置（齿轮，PanelUI 风格新设计）
    Bridge,    // 桥接模式（双向箭头连接）
    Direct     // 直连模式（闪电连接）
};

// center 为图标中心，size 为 24x24 视口缩放后的边长
void DrawIcon(ImDrawList* dl, IconId id, ImVec2 center, float size, ImU32 col);

} // namespace panel
