/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 */

/*
 * Testbench copy of SOF src/include/sof/audio/pipeline-trace.h (SOF edae121ca): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */

#ifndef __SOF_AUDIO_PIPELINE_TRACE_H__
#define __SOF_AUDIO_PIPELINE_TRACE_H__

#include <sof/trace/trace.h>
#include <user/trace.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>

/* pipeline tracing */
extern struct tr_ctx pipe_tr;

#define trace_pipe_get_id(pipe_p) ((pipe_p)->pipeline_id)
#define trace_pipe_get_subid(pipe_p) ((pipe_p)->comp_id)

#define LOG_ERR_PIPE(pipe_p, fmt, ...) \
	_log_message(LOG_LEVEL_CRITICAL, NULL, trace_pipe_get_id(pipe_p), \
		     trace_pipe_get_subid(pipe_p), fmt, ##__VA_ARGS__)

#define LOG_WRN_PIPE(pipe_p, fmt, ...) \
	_log_message(LOG_LEVEL_WARNING, NULL, trace_pipe_get_id(pipe_p), \
		     trace_pipe_get_subid(pipe_p), fmt, ##__VA_ARGS__)

#define LOG_INF_PIPE(pipe_p, fmt, ...) \
	_log_message(LOG_LEVEL_INFO, NULL, trace_pipe_get_id(pipe_p), \
		     trace_pipe_get_subid(pipe_p), fmt, ##__VA_ARGS__)

#define LOG_DBG_PIPE(pipe_p, fmt, ...) \
	_log_message(LOG_LEVEL_VERBOSE, NULL, trace_pipe_get_id(pipe_p), \
		     trace_pipe_get_subid(pipe_p), fmt, ##__VA_ARGS__)

/* legacy transition aliases, as in SOF */
#define pipe_cl_err(__e, ...) tr_err(&pipe_tr, __e, ##__VA_ARGS__)
#define pipe_cl_warn(__e, ...) tr_warn(&pipe_tr, __e, ##__VA_ARGS__)
#define pipe_cl_info(__e, ...) tr_info(&pipe_tr, __e, ##__VA_ARGS__)
#define pipe_cl_dbg(__e, ...) tr_dbg(&pipe_tr, __e, ##__VA_ARGS__)

#define pipe_err(pipe_p, __e, ...) LOG_ERR_PIPE(pipe_p, __e, ##__VA_ARGS__)
#define pipe_warn(pipe_p, __e, ...) LOG_WRN_PIPE(pipe_p, __e, ##__VA_ARGS__)
#define pipe_info(pipe_p, __e, ...) LOG_INF_PIPE(pipe_p, __e, ##__VA_ARGS__)
#define pipe_dbg(pipe_p, __e, ...) LOG_DBG_PIPE(pipe_p, __e, ##__VA_ARGS__)

#endif
