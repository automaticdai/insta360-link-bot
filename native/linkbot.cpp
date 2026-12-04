#include "linkbot.h"

#include <uvc_camera.h>

#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

struct lb_camera {
    UVCCameraInfo info;
    uvc::UVCCameraController std;
    uvc::UVCCameraExtendController ext;
    explicit lb_camera(const UVCCameraInfo& i) : info(i), std(i), ext(i) {}
};

namespace {

void copy_str(char* dst, const std::string& src) {
    std::strncpy(dst, src.c_str(), LB_STR - 1);
    dst[LB_STR - 1] = '\0';
}

int ok(bool r) { return r ? LB_OK : LB_E_SDK; }

// Run an SDK call, translating exceptions into error codes so none cross the C ABI.
template <typename F>
int guard(lb_camera* cam, F&& f) {
    if (!cam) return LB_E_ARG;
    try {
        return f(*cam);
    } catch (...) {
        return LB_E_EXCEPT;
    }
}

CameraControlRelativeInfo rel(int dir, int speed) {
    CameraControlRelativeInfo r;
    r.speed = speed;
    r.value = dir > 0   ? CameraControlRelativeValue::ClockwiseMove
              : dir < 0 ? CameraControlRelativeValue::AntiClockwiseMove
                        : CameraControlRelativeValue::Stop;
    return r;
}

}  // namespace

namespace {
FILE* g_orig_stdout = nullptr;
FILE* g_log = nullptr;
}  // namespace

extern "C" {

int lb_set_log_file(const char* path) {
    if (!g_orig_stdout) g_orig_stdout = stdout;
    FILE* next = g_orig_stdout;
    if (path) {
        next = std::fopen(path, "a");
        if (!next) return LB_E_ARG;
        std::setvbuf(next, nullptr, _IOLBF, 0);
    }
    std::fflush(stdout);
    stdout = next;  // the SDK resolves the global `stdout` at each call
    if (g_log && g_log != next) std::fclose(g_log);
    g_log = path ? next : nullptr;
    return LB_OK;
}

int lb_list(lb_device* out, int max) {
    if (max < 0 || (max > 0 && !out)) return LB_E_ARG;
    try {
        std::vector<UVCCameraInfo> list;
        uvc::GetUVCCameraList(list);
        for (int i = 0; i < max && i < static_cast<int>(list.size()); ++i) {
            const auto& c = list[i];
            out[i].vendor_id = c.vendor_id;
            out[i].product_id = c.product_id;
            out[i].video_index = c.video_device_index;
            out[i].location_id = c.location_id;
            copy_str(out[i].friendly_name, c.friendly_name);
            copy_str(out[i].display_name, c.display_name);
        }
        return static_cast<int>(list.size());
    } catch (...) {
        return LB_E_EXCEPT;
    }
}

lb_camera* lb_open(int index) {
    try {
        std::vector<UVCCameraInfo> list;
        uvc::GetUVCCameraList(list);
        if (index < 0 || index >= static_cast<int>(list.size())) return nullptr;
        return new lb_camera(list[index]);
    } catch (...) {
        return nullptr;
    }
}

void lb_close(lb_camera* cam) {
    try {
        delete cam;
    } catch (...) {
    }
}

int lb_get_info(lb_camera* cam, lb_info* out) {
    if (!out) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        std::memset(out, 0, sizeof(*out));
        std::string s;
        if (c.ext.GetSerialNumber(s)) copy_str(out->serial, s);
        s.clear();
        if (c.ext.GetCameraType(s)) copy_str(out->camera_type, s);
        DeviceInfo d;
        if (!c.ext.GetDeviceInfo(d)) return LB_E_SDK;
        copy_str(out->host_firmware, d.hostFirmwareVer);
        out->ptz_firmware = d.ptzFirmwareVer;
        out->host_hardware = d.hostHardwareVer;
        out->ptz_hardware = d.ptzHardwareVer;
        out->device_type = d.deviceType;
        return LB_OK;
    });
}

int lb_get_status(lb_camera* cam, int* streaming, int* cpu_temp, int* sensor_temp) {
    if (!streaming) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        DeviceStatus st;
        if (!c.ext.GetDeviceStatus(st)) return LB_E_SDK;
        *streaming = st.video_stream_is_opend ? 1 : 0;
        if (cpu_temp) *cpu_temp = st.cpu_temperature;
        if (sensor_temp) *sensor_temp = st.sensor_temperature;
        return LB_OK;
    });
}

int lb_media_formats(lb_camera* cam, lb_format* out, int max) {
    if (max < 0 || (max > 0 && !out)) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        std::vector<UVCMediaFormat> list;
        if (!c.std.GetMediaFormatList(list)) return LB_E_SDK;
        for (int i = 0; i < max && i < static_cast<int>(list.size()); ++i)
            out[i] = {list[i].width, list[i].height, list[i].framerate};
        return static_cast<int>(list.size());
    });
}

int lb_move(lb_camera* cam, int pan_dir, int pan_speed, int tilt_dir, int tilt_speed) {
    auto valid = [](int s) { return s >= 1 && s <= 10; };
    if ((pan_dir && !valid(pan_speed)) || (tilt_dir && !valid(tilt_speed))) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        return ok(c.ext.SetPanTiltRelative(rel(pan_dir, pan_dir ? pan_speed : 1),
                                           rel(tilt_dir, tilt_dir ? tilt_speed : 1)));
    });
}

int lb_get_pan_tilt(lb_camera* cam, int32_t* pan, int32_t* tilt) {
    if (!pan || !tilt) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.GetPanTiltAbsoluteValue(*pan, *tilt)); });
}

int lb_set_pan_tilt(lb_camera* cam, int32_t pan, int32_t tilt) {
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.SetPanTiltAbsolute(pan, tilt)); });
}

int lb_get_zoom_range(lb_camera* cam, lb_range* out) {
    if (!out) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        CameraControlInfo i{};
        if (!c.std.GetZoomAbsoluteRange(i)) return LB_E_SDK;
        *out = {i.min, i.max, i.step, i.def, i.cur};
        return LB_OK;
    });
}

int lb_get_zoom(lb_camera* cam, long* zoom) {
    if (!zoom) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) { return ok(c.std.GetZoomAbsolute(*zoom)); });
}

int lb_set_zoom(lb_camera* cam, long zoom) {
    return guard(cam, [&](lb_camera& c) { return ok(c.std.SetZoomAbsolute(zoom)); });
}

int lb_get_video_mode(lb_camera* cam, int* mode, int* status) {
    if (!mode) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        VideoMode m;
        VideoModeAuxiliaryData d;
        if (!c.ext.GetVideoMode(m, d)) return LB_E_SDK;
        *mode = static_cast<int>(m);
        if (status) *status = static_cast<int>(d.video_mode_status);
        return LB_OK;
    });
}

int lb_set_video_mode(lb_camera* cam, int mode) {
    return guard(cam, [&](lb_camera& c) {
        // The SDK asks callers to pass back the auxiliary data from GetVideoMode
        // (it holds whiteboard calibration), so read it first when possible.
        VideoMode cur;
        VideoModeAuxiliaryData d;
        c.ext.GetVideoMode(cur, d);
        return ok(c.ext.SetVideoMode(static_cast<VideoMode>(mode), d));
    });
}

int lb_get_composition(lb_camera* cam, int* style) {
    if (!style) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        CompositionStyle s;
        if (!c.ext.GetCompositionStyle(s)) return LB_E_SDK;
        *style = static_cast<int>(s);
        return LB_OK;
    });
}

int lb_set_composition(lb_camera* cam, int style) {
    if (style < 0 || style > 3) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        return ok(c.ext.SetCompositionStyle(static_cast<CompositionStyle>(style)));
    });
}

int lb_get_track_speed(lb_camera* cam, int* speed) {
    if (!speed) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        TrackSpeed s;
        if (!c.ext.GetTrackSpeed(s)) return LB_E_SDK;
        *speed = static_cast<int>(s);
        return LB_OK;
    });
}

int lb_set_track_speed(lb_camera* cam, int speed) {
    if (speed < 0 || speed > 2) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.SetTrackSpeed(static_cast<TrackSpeed>(speed))); });
}

int lb_get_feature(lb_camera* cam, int feature, int* enabled) {
    if (!enabled) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        std::map<ExtendFuction, bool> st;
        if (!c.ext.GetExtendFuncStatus(st)) return LB_E_SDK;
        auto it = st.find(static_cast<ExtendFuction>(feature));
        if (it == st.end()) return LB_E_SDK;
        *enabled = it->second ? 1 : 0;
        return LB_OK;
    });
}

int lb_set_feature(lb_camera* cam, int feature, int enable) {
    return guard(cam, [&](lb_camera& c) {
        return ok(c.ext.EnableExtendFuncWork(static_cast<ExtendFuction>(feature), enable != 0));
    });
}

int lb_get_privacy(lb_camera* cam, int* enabled) {
    if (!enabled) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) {
        int mode = 0;
        bool en = false;
        if (!c.ext.GetPrivacyMode(mode, en)) return LB_E_SDK;
        *enabled = en ? 1 : 0;
        return LB_OK;
    });
}

int lb_set_privacy(lb_camera* cam, int enable) {
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.SetPrivacyMode(enable != 0)); });
}

int lb_preset_count(lb_camera* cam, int* n) {
    if (!n) return LB_E_ARG;
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.GetPresetSupportNum(*n)); });
}

int lb_preset_goto(lb_camera* cam, int preset_id) {
    return guard(cam, [&](lb_camera& c) { return ok(c.ext.GotoPreset(preset_id)); });
}

}  // extern "C"
