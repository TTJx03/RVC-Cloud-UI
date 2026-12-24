#pragma once

#include <d3d11.h>
#include <wrl/client.h>
#include "panel.h"

namespace panel {

class ThemeReveal
{
public:
    void Start(ID3D11Device* device, ID3D11DeviceContext* context,
               ID3D11RenderTargetView* displayed, const FrameCtx& frame, float duration);
    void Advance(double now, bool animate);
    float RemainingSeconds() const { return active_ ? duration_ * (1.0f - progress_) : 0.0f; }
    ID3D11RenderTargetView* FrameTarget(ID3D11RenderTargetView* normal) const;
    void Composite(ID3D11DeviceContext* context, ID3D11RenderTargetView* target) const;
    void Cancel();

private:
    bool CreateProgram(ID3D11Device* device);
    bool CreateImages(ID3D11Device* device, ID3D11Texture2D* source);
    Microsoft::WRL::ComPtr<ID3D11VertexShader> vs_;
    Microsoft::WRL::ComPtr<ID3D11PixelShader> ps_;
    Microsoft::WRL::ComPtr<ID3D11Buffer> constants_;
    Microsoft::WRL::ComPtr<ID3D11Texture2D> previous_;
    Microsoft::WRL::ComPtr<ID3D11ShaderResourceView> previousView_, nextView_;
    Microsoft::WRL::ComPtr<ID3D11RenderTargetView> nextTarget_;
    bool active_ = false;
    ImVec2 origin_{}, size_{};
    double started_ = 0.0;
    float duration_ = 0.0f, progress_ = 0.0f, reach_ = 0.0f;
};

} // namespace panel
