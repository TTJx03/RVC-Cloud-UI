// ============================================================================
//  fonts.h — 字体装载
//  ImGui 1.92 起支持按需光栅化任意字号，所以这里只装三种字形来源，
//  绘制时用 dl->AddText(font, size, ...) 指定像素大小即可。
// ============================================================================
#pragma once

#include "imgui.h"

namespace panel {

struct Fonts
{
    ImFont* ui     = nullptr;   // 正文与默认控件
    ImFont* uiBold = nullptr;   // 标题与强调文字
    ImFont* mono   = nullptr;   // 时钟、数值和键帽采用等宽间距
    ImFont* home   = nullptr;   // 主页霞鹜文楷（子集）

    bool Load();
};

} // namespace panel
