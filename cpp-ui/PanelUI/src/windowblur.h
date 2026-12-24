#pragma once

#include <windows.h>
#include <memory>
#include "panel.h"

namespace panel {

// Composed below the UI swap chain, clipped to the panel and navigation rail.
class WindowBlur
{
public:
    WindowBlur();
    ~WindowBlur();
    bool Init(HWND hwnd);
    void Update(const WindowShape& shape, float radius, float opacity);
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace panel
