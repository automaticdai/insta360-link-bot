/*
 * linkbot: a small C ABI over Insta360's official Link SDK (C++).
 *
 * Every function returns LB_OK (0) on success or a negative LB_E* code.
 * Pan/tilt absolute values are in SDK units (3600 per degree).
 */
#pragma once
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LB_OK 0
#define LB_E_ARG -1      /* bad argument / null handle */
#define LB_E_SDK -2      /* SDK call returned false */
#define LB_E_NODEV -3    /* no camera at that index */
#define LB_E_EXCEPT -4   /* C++ exception inside the SDK */

#define LB_STR 128

typedef struct lb_camera lb_camera;

typedef struct {
    uint16_t vendor_id;
    uint16_t product_id;
    int video_index;
    uint32_t location_id;
    char friendly_name[LB_STR];
    char display_name[LB_STR];
} lb_device;

typedef struct {
    char serial[LB_STR];
    char camera_type[LB_STR];
    char host_firmware[LB_STR];
    int32_t ptz_firmware;
    int32_t host_hardware;
    int8_t ptz_hardware;
    int8_t device_type;
} lb_info;

typedef struct {
    long min, max, step, def, cur;
} lb_range;

/* The SDK logs verbosely to C `stdout`. Send those logs to `path` (append) instead,
 * without touching file descriptor 1; NULL restores the original stream. */
int lb_set_log_file(const char* path);

/* Discovery: writes up to `max` entries, returns the total count (>=0) or error. */
int lb_list(lb_device* out, int max);

/* Open camera at list index; NULL on failure. Close with lb_close. */
lb_camera* lb_open(int index);
void lb_close(lb_camera* cam);

int lb_get_info(lb_camera* cam, lb_info* out);

/* streaming: 1 if a host app has the video stream open (the gimbal is parked otherwise). */
int lb_get_status(lb_camera* cam, int* streaming, int* cpu_temp, int* sensor_temp);

typedef struct {
    int width, height, fps;
} lb_format;

/* Supported capture formats (from the SDK). Writes up to `max`, returns total count or error. */
int lb_media_formats(lb_camera* cam, lb_format* out, int max);

/* Gimbal. dir: -1, 0 (stop), +1. speed: 1..10. */
int lb_move(lb_camera* cam, int pan_dir, int pan_speed, int tilt_dir, int tilt_speed);
int lb_get_pan_tilt(lb_camera* cam, int32_t* pan, int32_t* tilt);
int lb_set_pan_tilt(lb_camera* cam, int32_t pan, int32_t tilt);

/* Zoom: 100 = 1x ... max from range. */
int lb_get_zoom_range(lb_camera* cam, lb_range* out);
int lb_get_zoom(lb_camera* cam, long* zoom);
int lb_set_zoom(lb_camera* cam, long zoom);

/* VideoMode enum values from the SDK (0 normal, 1 AI tracking, 4 whiteboard,
 * 5 overhead, 6 deskview, 7 group framing, 8 smart whiteboard). */
int lb_get_video_mode(lb_camera* cam, int* mode, int* status);
int lb_set_video_mode(lb_camera* cam, int mode);

/* CompositionStyle: 1 head, 2 half body, 3 full body. */
int lb_get_composition(lb_camera* cam, int* style);
int lb_set_composition(lb_camera* cam, int style);

/* TrackSpeed: 0 fast, 1 normal, 2 slow. */
int lb_get_track_speed(lb_camera* cam, int* speed);
int lb_set_track_speed(lb_camera* cam, int speed);

/* ExtendFuction enum index (see SDK uvc_common.h). */
int lb_get_feature(lb_camera* cam, int feature, int* enabled);
int lb_set_feature(lb_camera* cam, int feature, int enable);

int lb_get_privacy(lb_camera* cam, int* enabled);
int lb_set_privacy(lb_camera* cam, int enable);

int lb_preset_count(lb_camera* cam, int* n);
int lb_preset_goto(lb_camera* cam, int preset_id);

#ifdef __cplusplus
}
#endif
