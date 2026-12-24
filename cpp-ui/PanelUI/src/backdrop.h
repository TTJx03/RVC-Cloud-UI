// ============================================================================
//  backdrop.h — 背景壁纸 + 面板背板模糊
//
//  浏览器里 panel 的玻璃靠 backdrop-filter: blur() 实现，原生窗口没有这个
//  能力，所以这里自己做一遍：
//    1) 全屏着色器画出 .stage 的多层径向渐变壁纸
//    2) 在半分辨率浮点纹理上做横向、纵向高斯卷积，滑杆控制 sigma
//    3) 模糊结果作为纹理交给 ImGui，面板按圆角裁切后叠上去
//  这样「模糊半径」滑杆是真的在改画面。
// ============================================================================
#pragma once

#include <d3d11.h>
#include "imgui.h"

namespace panel {

class Backdrop
{
public:
    bool Init(ID3D11Device* device, ID3D11DeviceContext* context);
    void Shutdown();
    void Resize(int width, int height);

    // 尺寸或参数变化时更新背景纹理
    void Render(float blurRadius, float saturation);

    ImTextureID Wallpaper() const { return (ImTextureID)(intptr_t)wallSRV_; }
    ImTextureID Blurred()   const { return (ImTextureID)(intptr_t)blurSRV_; }
    ImTextureID Noise();
    ImTextureID HoverLight() const { return (ImTextureID)(intptr_t)hoverLightSRV_; }

    int Width()  const { return width_; }
    int Height() const { return height_; }

private:
    bool CompileShaders();
    bool CreateStates();
    bool CreateNoise();
    bool CreateHoverLight();
    bool CreateTargets(int w, int h);
    bool EnsureBlurTargets();
    void ReleaseTargets();

    void BindTarget(ID3D11RenderTargetView* rtv, int w, int h);

    ID3D11Device*        device_ = nullptr;
    ID3D11DeviceContext* context_ = nullptr;

    ID3D11VertexShader*  vs_        = nullptr;
    ID3D11PixelShader*   psWall_    = nullptr;
    ID3D11PixelShader*   psDown_    = nullptr;
    ID3D11PixelShader*   psBlur_    = nullptr;
    ID3D11Buffer*        cb_        = nullptr;
    ID3D11SamplerState*  sampler_   = nullptr;

    // 全屏壁纸
    ID3D11Texture2D*          wallTex_ = nullptr;
    ID3D11RenderTargetView*   wallRTV_ = nullptr;
    ID3D11ShaderResourceView* wallSRV_ = nullptr;

    // 半分辨率模糊链
    ID3D11Texture2D*          halfTex_ = nullptr;
    ID3D11RenderTargetView*   halfRTV_ = nullptr;
    ID3D11ShaderResourceView* halfSRV_ = nullptr;

    ID3D11Texture2D*          aTex_ = nullptr;
    ID3D11RenderTargetView*   aRTV_ = nullptr;
    ID3D11ShaderResourceView* aSRV_ = nullptr;

    ID3D11Texture2D*          bTex_ = nullptr;
    ID3D11RenderTargetView*   bRTV_ = nullptr;
    ID3D11ShaderResourceView* bSRV_ = nullptr;

    ID3D11ShaderResourceView* blurSRV_ = nullptr;   // 借用壁纸或卷积结果
    bool sourceReady_ = false;
    bool halfReady_ = false;
    float cachedRadius_ = -1.0f;
    float cachedSaturation_ = 1.0f;

    // 噪点
    ID3D11ShaderResourceView* noiseSRV_ = nullptr;
    ID3D11ShaderResourceView* hoverLightSRV_ = nullptr;

    int width_  = 0;
    int height_ = 0;
    int qw_     = 1;
    int qh_     = 1;
};

} // namespace panel
