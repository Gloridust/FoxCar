// 板端摄像头：RKMPI（rockit）+ rkaiq。参考 luckfox_pico_rkmpi_example 的 VI/VENC 用法。
//   VI 通道 0（全视场 16:9，默认 512x288）硬件绑定 VENC 0（MJPEG）→ 网页视频流，CPU 不参与
//   VI 通道 1（默认 352x198）取帧 → 中心裁成 320x192（5:3）→ 推理；录制时送 VENC 1 编码成 JPEG
// 注意：rkipc 占用摄像头，启动前会结束 rkipc 进程（不调用 RkLunch-stop.sh，它会顺带杀掉 udhcpc）。
#include <dirent.h>
#include <signal.h>
#include <unistd.h>

#include <atomic>
#include <cctype>
#include <cmath>
#include <cstring>
#include <mutex>
#include <thread>

#include "camera/camera.hpp"
#include "camera/hw_jpeg.hpp"
#include "common/config.hpp"
#include "common/log.hpp"
#include "common/util.hpp"
#include "sample_comm.h"

namespace fc {

namespace {

const int kSensorW = 2304, kSensorH = 1296;

std::vector<int> find_pids(const char* comm) {
    std::vector<int> pids;
    for (const auto& name : list_dir("/proc")) {
        if (name.empty() || name[0] < '0' || name[0] > '9') continue;
        std::string c;
        if (read_file("/proc/" + name + "/comm", c) && trim(c) == comm) pids.push_back(atoi(name.c_str()));
    }
    return pids;
}

// 找摄像头传感器的子设备。没接摄像头时 rkaiq 初始化会直接让进程崩溃，必须先检查。
// 开机脚本 insmod_ko.sh 会加载全部传感器驱动，再卸掉没有识别到硬件的那些；
// 识别到的传感器会出现在 /sys/class/video4linux/v4l-subdevN/name，例如 "m00_b_sc3336 4-0030"。
bool find_sensor(std::string* entity, std::string* seen) {
    for (const auto& e : list_dir("/sys/class/video4linux")) {
        if (!starts_with(e, "v4l-subdev")) continue;
        std::string n;
        if (!read_file("/sys/class/video4linux/" + e + "/name", n)) continue;
        n = trim(n);
        if (seen) *seen += (seen->empty() ? "" : "，") + e + "=" + n;
        if (n.empty() || starts_with(n, "rockchip-") || starts_with(n, "rkisp") || starts_with(n, "rkcif")) continue;
        *entity = n;
        return true;
    }
    return false;
}

// "m00_b_sc3336 4-0030" → "SC3336"
std::string sensor_model(const std::string& entity) {
    std::string s = entity.substr(0, entity.find(' '));
    if (s.size() > 6 && s[0] == 'm' && s[3] == '_' && s[5] == '_') s = s.substr(6);
    for (auto& ch : s) ch = static_cast<char>(toupper(static_cast<unsigned char>(ch)));
    return s;
}

void stop_rkipc() {
    auto pids = find_pids("rkipc");
    if (pids.empty()) return;
    LOGI("结束 rkipc（它占用摄像头）");
    for (int p : pids) kill(p, SIGTERM);
    for (int i = 0; i < 30 && !find_pids("rkipc").empty(); i++) usleep(100 * 1000);
    for (int p : find_pids("rkipc")) kill(p, SIGKILL);
    usleep(200 * 1000);
}

bool venc_create(int ch, int w, int h, int quality, int fps, std::string* err) {
    VENC_CHN_ATTR_S attr;
    memset(&attr, 0, sizeof(attr));
    attr.stVencAttr.enType = RK_VIDEO_ID_MJPEG;
    attr.stVencAttr.enPixelFormat = RK_FMT_YUV420SP;
    attr.stVencAttr.u32PicWidth = w;
    attr.stVencAttr.u32PicHeight = h;
    attr.stVencAttr.u32VirWidth = w;
    attr.stVencAttr.u32VirHeight = h;
    attr.stVencAttr.u32StreamBufCnt = 2;
    attr.stVencAttr.u32BufSize = w * h * 3 / 2;
    attr.stVencAttr.enMirror = MIRROR_NONE;
    attr.stRcAttr.enRcMode = VENC_RC_MODE_MJPEGFIXQP;
    attr.stRcAttr.stMjpegFixQp.u32Qfactor = static_cast<RK_U32>(clamp(quality, 1, 99));
    attr.stRcAttr.stMjpegFixQp.u32SrcFrameRateNum = 30;
    attr.stRcAttr.stMjpegFixQp.u32SrcFrameRateDen = 1;
    attr.stRcAttr.stMjpegFixQp.fr32DstFrameRateNum = static_cast<RK_U32>(fps);
    attr.stRcAttr.stMjpegFixQp.fr32DstFrameRateDen = 1;
    RK_S32 ret = RK_MPI_VENC_CreateChn(ch, &attr);
    if (ret != RK_SUCCESS) {
        if (err) *err = "VENC " + std::to_string(ch) + " 创建失败 0x" + std::to_string(ret);
        return false;
    }
    VENC_RECV_PIC_PARAM_S recv;
    memset(&recv, 0, sizeof(recv));
    recv.s32RecvPicNum = -1;
    RK_MPI_VENC_StartRecvFrame(ch, &recv);
    return true;
}

bool vi_chn_create(int ch, int w, int h, std::string* err) {
    VI_CHN_ATTR_S a;
    memset(&a, 0, sizeof(a));
    a.stIspOpt.u32BufCount = 4;
    a.stIspOpt.enMemoryType = VI_V4L2_MEMORY_TYPE_DMABUF;
    a.stSize.u32Width = w;
    a.stSize.u32Height = h;
    a.enPixelFormat = RK_FMT_YUV420SP;
    a.enCompressMode = COMPRESS_MODE_NONE;
    a.u32Depth = 2;
    a.stFrameRate.s32SrcFrameRate = -1;
    a.stFrameRate.s32DstFrameRate = -1;
    RK_S32 ret = RK_MPI_VI_SetChnAttr(0, ch, &a);
    ret |= RK_MPI_VI_EnableChn(0, ch);
    if (ret != RK_SUCCESS) {
        if (err) *err = "VI 通道 " + std::to_string(ch) + "（" + std::to_string(w) + "x" + std::to_string(h) + "）启用失败";
        return false;
    }
    return true;
}

class HwJpegImpl : public HwJpeg {
public:
    HwJpegImpl(int chn, int w, int h) : chn_(chn), w_(w), h_(h) {}
    ~HwJpegImpl() override {
        if (venc_) {
            RK_MPI_VENC_StopRecvFrame(chn_);
            RK_MPI_VENC_DestroyChn(chn_);
        }
        if (pool_ != MB_INVALID_POOLID) RK_MPI_MB_DestroyPool(pool_);
    }

    bool init(int quality, std::string* err) {
        if (w_ % 16 || h_ % 2) {
            if (err) *err = "硬件 JPEG 要求宽度是 16 的倍数";
            return false;
        }
        if (!venc_create(chn_, w_, h_, quality, 30, err)) return false;
        venc_ = true;
        MB_POOL_CONFIG_S pc;
        memset(&pc, 0, sizeof(pc));
        pc.u64MBSize = static_cast<RK_U64>(w_) * h_ * 3 / 2;
        pc.u32MBCnt = 2;
        pc.enAllocType = MB_ALLOC_TYPE_DMA;
        pool_ = RK_MPI_MB_CreatePool(&pc);
        if (pool_ == MB_INVALID_POOLID) {
            if (err) *err = "MB 内存池创建失败";
            return false;
        }
        return true;
    }

    bool encode(const Nv12View& f, std::vector<uint8_t>* out) override {
        if (f.w != w_ || f.h != h_) return false;
        std::lock_guard<std::mutex> lk(mu_);
        MB_BLK blk = RK_MPI_MB_GetMB(pool_, static_cast<RK_U64>(w_) * h_ * 3 / 2, RK_TRUE);
        if (!blk) return false;
        auto* dst = static_cast<uint8_t*>(RK_MPI_MB_Handle2VirAddr(blk));
        for (int y = 0; y < h_; y++) memcpy(dst + static_cast<size_t>(y) * w_, f.y + static_cast<size_t>(y) * f.y_stride, w_);
        uint8_t* duv = dst + static_cast<size_t>(w_) * h_;
        for (int y = 0; y < h_ / 2; y++)
            memcpy(duv + static_cast<size_t>(y) * w_, f.uv + static_cast<size_t>(y) * f.uv_stride, w_);
        RK_MPI_SYS_MmzFlushCache(blk, RK_FALSE);
        VIDEO_FRAME_INFO_S vf;
        memset(&vf, 0, sizeof(vf));
        vf.stVFrame.pMbBlk = blk;
        vf.stVFrame.u32Width = w_;
        vf.stVFrame.u32Height = h_;
        vf.stVFrame.u32VirWidth = w_;
        vf.stVFrame.u32VirHeight = h_;
        vf.stVFrame.enPixelFormat = RK_FMT_YUV420SP;
        vf.stVFrame.u32FrameFlag = 160;
        bool ok = RK_MPI_VENC_SendFrame(chn_, &vf, 1000) == RK_SUCCESS;
        if (ok) {
            VENC_STREAM_S st;
            VENC_PACK_S pack;
            memset(&st, 0, sizeof(st));
            memset(&pack, 0, sizeof(pack));
            st.pstPack = &pack;
            ok = RK_MPI_VENC_GetStream(chn_, &st, 1000) == RK_SUCCESS;
            if (ok) {
                auto* p = static_cast<uint8_t*>(RK_MPI_MB_Handle2VirAddr(st.pstPack->pMbBlk));
                out->assign(p, p + st.pstPack->u32Len);
                RK_MPI_VENC_ReleaseStream(chn_, &st);
            }
        }
        RK_MPI_MB_ReleaseMB(blk);
        return ok && out->size() > 4;
    }

private:
    int chn_, w_, h_;
    bool venc_ = false;
    MB_POOL pool_ = MB_INVALID_POOLID;
    std::mutex mu_;
};

class RkmpiCamera : public Camera {
public:
    explicit RkmpiCamera(const Config& cfg) {
        sw_ = cfg.get_int("stream_width");
        sh_ = cfg.get_int("stream_height");
        rw_ = cfg.get_int("record_width");
        rh_ = cfg.get_int("record_height");
        vw_ = cfg.get_int("camera_vi1_width");
        vh_ = cfg.get_int("camera_vi1_height");
        stream_fps_ = clamp(cfg.get_int("stream_fps"), 1, 30);
        frame_fps_ = clamp(cfg.get_int("record_fps"), 1, 30);
        stream_q_ = cfg.get_int("stream_quality");
        record_q_ = cfg.get_int("record_quality");
        hfov_ = cfg.get_double("camera_hfov_deg");
        // 在 VI 通道 1 的图像里居中裁出录制尺寸（偶数坐标）
        x0_ = ((vw_ - rw_) / 2) & ~1;
        y0_ = ((vh_ - rh_) / 2) & ~1;
    }
    ~RkmpiCamera() override { stop(); }

    bool start(const Sinks& sinks, std::string* err) override {
        sinks_ = sinks;
        if (rw_ > vw_ || rh_ > vh_ || rw_ % 2 || rh_ % 2) {
            if (err) *err = "录制尺寸必须是偶数且不大于 VI 通道 1 的尺寸";
            return false;
        }
        std::string entity, seen;
        if (!find_sensor(&entity, &seen)) {
            if (err) *err = "没有检测到摄像头（排线没插好，或开机时没接）";
            LOGI("现有的 v4l 子设备：%s", seen.empty() ? "无" : seen.c_str());
            return false;
        }
        sensor_ = sensor_model(entity);
        if (sensor_ != "SC3336") LOGW("传感器是 %s，裁剪元数据按 SC3336（2304x1296）计算", sensor_.c_str());
        stop_rkipc();
        const char* iq = is_dir("/etc/iqfiles") ? "/etc/iqfiles" : "/oem/usr/share/iqfiles";
        if (SAMPLE_COMM_ISP_Init(0, RK_AIQ_WORKING_MODE_NORMAL, RK_FALSE, iq) != RK_SUCCESS) {
            if (err) *err = "ISP 初始化失败（摄像头没接好或型号不对）";
            return false;
        }
        isp_ = true;
        if (SAMPLE_COMM_ISP_Run(0) != RK_SUCCESS) {
            if (err) *err = "ISP 启动失败";
            stop();
            return false;
        }
        if (RK_MPI_SYS_Init() != RK_SUCCESS) {
            if (err) *err = "RK_MPI_SYS_Init 失败";
            stop();
            return false;
        }
        sys_ = true;
        // VI 设备
        VI_DEV_ATTR_S dev;
        memset(&dev, 0, sizeof(dev));
        if (RK_MPI_VI_GetDevAttr(0, &dev) == RK_ERR_VI_NOT_CONFIG) RK_MPI_VI_SetDevAttr(0, &dev);
        if (RK_MPI_VI_GetDevIsEnable(0) != RK_SUCCESS) {
            if (RK_MPI_VI_EnableDev(0) != RK_SUCCESS) {
                if (err) *err = "VI 设备启用失败";
                stop();
                return false;
            }
            VI_DEV_BIND_PIPE_S bind;
            memset(&bind, 0, sizeof(bind));
            bind.u32Num = 1;
            bind.PipeId[0] = 0;
            RK_MPI_VI_SetDevBindPipe(0, &bind);
        }
        dev_ = true;
        if (!vi_chn_create(0, sw_, sh_, err)) return stop(), false;
        chn0_ = true;
        if (!vi_chn_create(1, vw_, vh_, err)) return stop(), false;
        chn1_ = true;
        if (!venc_create(0, sw_, sh_, stream_q_, stream_fps_, err)) return stop(), false;
        venc0_ = true;
        MPP_CHN_S src{}, dst{};
        src.enModId = RK_ID_VI;
        src.s32DevId = 0;
        src.s32ChnId = 0;
        dst.enModId = RK_ID_VENC;
        dst.s32DevId = 0;
        dst.s32ChnId = 0;
        if (RK_MPI_SYS_Bind(&src, &dst) != RK_SUCCESS) {
            if (err) *err = "VI0 绑定 VENC0 失败";
            stop();
            return false;
        }
        bound_ = true;
        // 录制用的硬件 JPEG：失败就退回软件编码
        std::string e;
        jpeg_ = make_hw_jpeg(1, rw_, rh_, record_q_, &e);
        if (!jpeg_) LOGW("硬件 JPEG 不可用（%s），录制改用软件编码（每帧约 17ms CPU）", e.c_str());
        running_ = true;
        stream_thread_ = std::thread([this] { stream_loop(); });
        frame_thread_ = std::thread([this] { frame_loop(); });
        return true;
    }

    void stop() override {
        if (running_.exchange(false)) {
            if (stream_thread_.joinable()) stream_thread_.join();
            if (frame_thread_.joinable()) frame_thread_.join();
        }
        if (bound_) {
            MPP_CHN_S src{}, dst{};
            src.enModId = RK_ID_VI;
            dst.enModId = RK_ID_VENC;
            RK_MPI_SYS_UnBind(&src, &dst);
            bound_ = false;
        }
        if (venc0_) {
            RK_MPI_VENC_StopRecvFrame(0);
            RK_MPI_VENC_DestroyChn(0);
            venc0_ = false;
        }
        jpeg_.reset();
        if (chn0_) RK_MPI_VI_DisableChn(0, 0), chn0_ = false;
        if (chn1_) RK_MPI_VI_DisableChn(0, 1), chn1_ = false;
        if (dev_) RK_MPI_VI_DisableDev(0), dev_ = false;
        if (sys_) RK_MPI_SYS_Exit(), sys_ = false;
        if (isp_) SAMPLE_COMM_ISP_Stop(0), isp_ = false;
    }

    bool encode_jpeg(const Nv12View& f, int quality, std::vector<uint8_t>* out) override {
        // 硬件编码器的质量在创建时固定（record_quality）
        if (!jpeg_) return jpeg_encode_nv12(f, quality, out);
        return jpeg_->encode(f, out);
    }

    double frame_fps() const override { return meter_.rate(mono_ns()); }

    nlohmann::json meta() const override {
        double sx = static_cast<double>(kSensorW) / vw_, sy = static_cast<double>(kSensorH) / vh_;
        nlohmann::json crop = {std::lround(x0_ * sx), std::lround(y0_ * sy), std::lround((x0_ + rw_) * sx),
                               std::lround((y0_ + rh_) * sy)};
        return {{"sensor", sensor_}, {"width", rw_}, {"height", rh_}, {"fps", frame_fps_},
                {"crop", crop},      {"hfov_deg", hfov_ > 0 ? nlohmann::json(hfov_) : nlohmann::json(nullptr)},
                {"jpeg", jpeg_ ? "hw" : "sw"}};
    }

    std::string describe() const override {
        return sensor_ + "/RKMPI 视频流 " + std::to_string(sw_) + "x" + std::to_string(sh_) + "，推理/录制 " +
               std::to_string(rw_) + "x" + std::to_string(rh_) + (jpeg_ ? "（硬件 JPEG）" : "（软件 JPEG）");
    }

private:
    void stream_loop() {
        VENC_STREAM_S st;
        VENC_PACK_S pack;
        while (running_) {
            memset(&st, 0, sizeof(st));
            memset(&pack, 0, sizeof(pack));
            st.pstPack = &pack;
            if (RK_MPI_VENC_GetStream(0, &st, 500) != RK_SUCCESS) continue;
            auto* p = static_cast<uint8_t*>(RK_MPI_MB_Handle2VirAddr(st.pstPack->pMbBlk));
            auto jpeg = std::make_shared<std::vector<uint8_t>>(p, p + st.pstPack->u32Len);
            RK_MPI_VENC_ReleaseStream(0, &st);
            if (sinks_.on_stream) sinks_.on_stream(jpeg, mono_ns());
        }
    }

    void frame_loop() {
        int64_t period = 1000000000LL / frame_fps_;
        int64_t next = 0;
        uint64_t seq = 0;
        while (running_) {
            VIDEO_FRAME_INFO_S f;
            memset(&f, 0, sizeof(f));
            if (RK_MPI_VI_GetChnFrame(0, 1, &f, 500) != RK_SUCCESS) continue;
            int64_t now = mono_ns();
            if (now >= next) {
                next = std::max(next + period, now - period / 2);
                auto* base = static_cast<uint8_t*>(RK_MPI_MB_Handle2VirAddr(f.stVFrame.pMbBlk));
                if (base) {
                    int stride = static_cast<int>(f.stVFrame.u32VirWidth ? f.stVFrame.u32VirWidth : f.stVFrame.u32Width);
                    int vh = static_cast<int>(f.stVFrame.u32VirHeight ? f.stVFrame.u32VirHeight : f.stVFrame.u32Height);
                    Nv12View full;
                    full.y = base;
                    full.uv = base + static_cast<size_t>(stride) * vh;
                    full.w = static_cast<int>(f.stVFrame.u32Width);
                    full.h = static_cast<int>(f.stVFrame.u32Height);
                    full.y_stride = stride;
                    full.uv_stride = stride;
                    Nv12View crop = nv12_crop(full, x0_, y0_, rw_, rh_);
                    // 帧时间戳：PTS 是微秒；与单调时钟差太多时改用取帧时间
                    int64_t t = static_cast<int64_t>(f.stVFrame.u64PTS) * 1000;
                    if (t <= 0 || std::llabs(t - now) > 1000000000LL) t = now;
                    meter_.tick(now);
                    if (sinks_.on_frame && crop.w == rw_ && crop.h == rh_) sinks_.on_frame(crop, t, seq++);
                }
            }
            RK_MPI_VI_ReleaseChnFrame(0, 1, &f);
        }
    }

    Sinks sinks_;
    std::string sensor_ = "SC3336";
    int sw_, sh_, rw_, rh_, vw_, vh_, stream_fps_, frame_fps_, stream_q_, record_q_;
    int x0_ = 0, y0_ = 0;
    double hfov_ = 0;
    bool isp_ = false, sys_ = false, dev_ = false, chn0_ = false, chn1_ = false;
    bool venc0_ = false, bound_ = false;
    std::unique_ptr<HwJpeg> jpeg_;
    RateMeter meter_;
    std::atomic<bool> running_{false};
    std::thread stream_thread_, frame_thread_;
};

}  // namespace

std::unique_ptr<Camera> make_rkmpi_camera(const Config& cfg) { return std::make_unique<RkmpiCamera>(cfg); }

bool rkmpi_sys_init(std::string* err) {
    if (RK_MPI_SYS_Init() == RK_SUCCESS) return true;
    if (err) *err = "RK_MPI_SYS_Init 失败（rockit 驱动没加载？）";
    return false;
}

void rkmpi_sys_exit() { RK_MPI_SYS_Exit(); }

std::unique_ptr<HwJpeg> make_hw_jpeg(int venc_chn, int width, int height, int quality, std::string* err) {
    auto j = std::make_unique<HwJpegImpl>(venc_chn, width, height);
    if (!j->init(quality, err)) return nullptr;
    return j;
}

}  // namespace fc
