// ============================================================================
//  fonts.cpp
// ============================================================================
#include "fonts.h"
#include "../res/resource.h"
#include "home_font_data.h"
#include <windows.h>
#include <cstdio>

namespace panel {

bool Fonts::Load()
{
    const HMODULE module = GetModuleHandleW(nullptr);
    const HRSRC resource = FindResourceW(module, MAKEINTRESOURCEW(IDR_OPPO_FONT), RT_RCDATA);
    if (!resource) return false;
    const DWORD bytes = SizeofResource(module, resource);
    const HGLOBAL loaded = LoadResource(module, resource);
    void* data = loaded ? LockResource(loaded) : nullptr;
    if (!data || !bytes) return false;

    ImGuiIO& io = ImGui::GetIO();
    io.Fonts->Clear();
    ImFontConfig cfg;
    // All three styles read the same read-only PE resource for the process lifetime.
    cfg.FontDataOwnedByAtlas = false;
    cfg.FontDataIsPersistent = true;
    cfg.OversampleH = 2;
    cfg.OversampleV = 1;
    auto add = [&](const char* name, float size) {
        std::snprintf(cfg.Name, sizeof(cfg.Name), "%s", name);
        return io.Fonts->AddFontFromMemoryTTF(data, static_cast<int>(bytes), size, &cfg);
    };

    ui = add("OPPOSans Heavy", 16.0f);
    io.FontDefault = ui;
    cfg.RasterizerMultiply = 1.15f;
    uiBold = add("OPPOSans Heavy (heading)", 24.0f);
    cfg.RasterizerMultiply = 1.0f;
    // The supplied face has a narrower '1'. Keep clocks and value labels stable.
    cfg.GlyphMinAdvanceX = cfg.GlyphMaxAdvanceX = 8.25f;
    mono = add("OPPOSans Heavy (fixed width)", 12.0f);
    {
        ImFontConfig homeCfg;
        homeCfg.FontDataOwnedByAtlas = false;
        homeCfg.FontDataIsPersistent = true;
        std::snprintf(homeCfg.Name, sizeof(homeCfg.Name), "%s",
                      "LXGW WenKai (home)");
        home = io.Fonts->AddFontFromMemoryTTF(
            const_cast<unsigned char*>(kHomeFontData),
            static_cast<int>(kHomeFontSize), 16.0f, &homeCfg);
    }
    return ui && uiBold && mono;
}

} // namespace panel
