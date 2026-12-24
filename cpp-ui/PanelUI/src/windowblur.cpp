#include "windowblur.h"

#include <dwmapi.h>
#include <d2d1effects.h>
#include <DispatcherQueue.h>
#include <wrl/wrappers/corewrappers.h>
#include <windows.graphics.effects.interop.h>
#include <windows.ui.composition.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Foundation.Collections.h>
#include <winrt/Windows.Graphics.Effects.h>
#include <winrt/Windows.System.h>
#include <winrt/Windows.UI.Composition.h>
#include <winrt/Windows.UI.Composition.Desktop.h>

#pragma comment(lib, "windowsapp.lib")
#pragma comment(lib, "CoreMessaging.lib")
#pragma comment(lib, "dxguid.lib")

namespace panel {
namespace wc = winrt::Windows::UI::Composition;
namespace ge = winrt::Windows::Graphics::Effects;
namespace ae = ABI::Windows::Graphics::Effects;

namespace {
// Expose the D2D Gaussian effect to the system compositor without a Win2D dependency.
struct Gaussian : winrt::implements<Gaussian, ge::IGraphicsEffect, ge::IGraphicsEffectSource,
                                    ae::IGraphicsEffectD2D1Interop>
{
    explicit Gaussian(ge::IGraphicsEffectSource const& source) : source_(source) {}
    winrt::hstring Name() const { return name_; }
    void Name(winrt::hstring const& value) { name_ = value; }
    HRESULT STDMETHODCALLTYPE GetEffectId(GUID* id) noexcept override
    {
        *id = CLSID_D2D1GaussianBlur;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetNamedPropertyMapping(LPCWSTR name, UINT* index,
        ae::GRAPHICS_EFFECT_PROPERTY_MAPPING* mapping) noexcept override
    {
        if (_wcsicmp(name, L"Radius") != 0) return E_INVALIDARG;
        *index = D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION;
        *mapping = ae::GRAPHICS_EFFECT_PROPERTY_MAPPING_DIRECT;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetPropertyCount(UINT* count) noexcept override
    {
        *count = 3;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetProperty(UINT index, ABI::Windows::Foundation::IPropertyValue** out) noexcept override
    {
        *out = nullptr;
        using winrt::Windows::Foundation::PropertyValue;
        try
        {
            winrt::Windows::Foundation::IInspectable value{nullptr};
            switch (index)
            {
            case D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION: value = PropertyValue::CreateSingle(kDefaultBlurRadius); break;
            case D2D1_GAUSSIANBLUR_PROP_OPTIMIZATION: value = PropertyValue::CreateUInt32(D2D1_GAUSSIANBLUR_OPTIMIZATION_BALANCED); break;
            case D2D1_GAUSSIANBLUR_PROP_BORDER_MODE: value = PropertyValue::CreateUInt32(D2D1_BORDER_MODE_HARD); break;
            default: return E_INVALIDARG;
            }
            return winrt::get_unknown(value)->QueryInterface(IID_PPV_ARGS(out));
        }
        catch (...) { return winrt::to_hresult(); }
    }
    HRESULT STDMETHODCALLTYPE GetSourceCount(UINT* count) noexcept override { *count = 1; return S_OK; }
    HRESULT STDMETHODCALLTYPE GetSource(UINT index, ae::IGraphicsEffectSource** out) noexcept override
    {
        *out = nullptr;
        if (index != 0) return E_INVALIDARG;
        return winrt::get_unknown(source_)->QueryInterface(IID_PPV_ARGS(out));
    }
private:
    winrt::hstring name_{L"Gaussian"};
    ge::IGraphicsEffectSource source_;
};
}

struct WindowBlur::Impl
{
    Microsoft::WRL::Wrappers::RoInitializeWrapper apartment{RO_INIT_SINGLETHREADED};
    winrt::Windows::System::DispatcherQueueController queue{nullptr};
    wc::Compositor compositor{nullptr};
    wc::Desktop::DesktopWindowTarget target{nullptr};
    wc::ContainerVisual root{nullptr};
    struct Surface
    {
        wc::SpriteVisual layer{nullptr};
        wc::CompositionRoundedRectangleGeometry geometry{nullptr};
        RoundedBounds bounds{};
    };
    Surface panel, rail;
    PanelProjection projection;
    wc::CompositionEffectBrush brush{nullptr};
    float lastRadius = -1, lastOpacity = -1;
};

WindowBlur::WindowBlur() = default;
WindowBlur::~WindowBlur() = default;

bool WindowBlur::Init(HWND hwnd)
{
    const BOOL enabled = TRUE;
    if (FAILED(DwmSetWindowAttribute(hwnd, DWMWA_USE_HOSTBACKDROPBRUSH, &enabled, sizeof(enabled)))) return false;
    try
    {
        auto impl = std::make_unique<Impl>();
        if (FAILED(static_cast<HRESULT>(impl->apartment))) return false;
        DispatcherQueueOptions options{sizeof(options), DQTYPE_THREAD_CURRENT, DQTAT_COM_STA};
        if (!winrt::Windows::System::DispatcherQueue::GetForCurrentThread())
            winrt::check_hresult(CreateDispatcherQueueController(options,
                reinterpret_cast<PDISPATCHERQUEUECONTROLLER*>(winrt::put_abi(impl->queue))));
        impl->compositor = wc::Compositor();
        auto& comp = impl->compositor;
        auto desktop = comp.as<ABI::Windows::UI::Composition::Desktop::ICompositorDesktopInterop>();
        winrt::check_hresult(desktop->CreateDesktopWindowTarget(hwnd, FALSE,
            reinterpret_cast<ABI::Windows::UI::Composition::Desktop::IDesktopWindowTarget**>(winrt::put_abi(impl->target))));
        wc::CompositionEffectSourceParameter source{L"Backdrop"};
        auto effect = winrt::make<Gaussian>(source);
        auto factory = comp.CreateEffectFactory(effect, {L"Gaussian.Radius"});
        impl->brush = factory.CreateBrush();
        impl->brush.SetSourceParameter(L"Backdrop", comp.CreateHostBackdropBrush());
        impl->root = comp.CreateContainerVisual();
        impl->root.Opacity(0);
        for (auto surface : { &impl->panel, &impl->rail })
        {
            surface->layer = comp.CreateSpriteVisual();
            surface->layer.Brush(impl->brush);
            surface->geometry = comp.CreateRoundedRectangleGeometry();
            surface->layer.Clip(comp.CreateGeometricClip(surface->geometry));
            impl->root.Children().InsertAtTop(surface->layer);
        }
        impl->target.Root(impl->root);
        impl_ = std::move(impl);
        return true;
    }
    catch (const winrt::hresult_error& error)
    {
        OutputDebugStringW(error.message().c_str());
        return false;
    }
}

void WindowBlur::Update(const WindowShape& shape, float radius, float opacity)
{
    if (!impl_) return;
    auto& b = *impl_;
    auto place = [](Impl::Surface& surface, const RoundedBounds& bounds) {
        if (surface.bounds == bounds) return;
        winrt::Windows::Foundation::Numerics::float2 size{float(bounds.right - bounds.left), float(bounds.bottom - bounds.top)};
        const float corner = 0.5f * bounds.diameter;
        surface.layer.Offset({float(bounds.left), float(bounds.top), 0});
        surface.layer.Size(size);
        surface.geometry.Size(size);
        surface.geometry.CornerRadius({corner, corner});
        surface.bounds = bounds;
    };
    const bool geometryChanged = !(b.panel.bounds == shape.panel);
    place(b.panel, shape.panel);
    place(b.rail, shape.rail);
    const auto& plane = shape.projection;
    if (geometryChanged || b.projection != plane)
    {
        const auto& p = shape.panel;
        const float x = (p.right - p.left) * 0.5f, y = (p.bottom - p.top) * 0.5f;
        const float dx = plane.depthX, dy = plane.depthY;
        const float w = 1 - dx*x - dy*y;
        b.panel.layer.TransformMatrix({plane.xx+x*dx, plane.xy+y*dx, 0, dx,
                                      plane.xy+x*dy, plane.yy+y*dy, 0, dy,
                                      0, 0, 1, 0,
                                      x*w - plane.xx*x - plane.xy*y,
                                      y*w - plane.xy*x - plane.yy*y, 0, w});
        b.projection = plane;
    }
    if (radius != b.lastRadius)
    {
        b.brush.Properties().InsertScalar(L"Gaussian.Radius", radius);
        b.lastRadius = radius;
    }
    if (opacity != b.lastOpacity)
    {
        b.root.Opacity(opacity);
        b.lastOpacity = opacity;
    }
}
} // namespace panel
