/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 *         Keyon Jie <yang.jie@linux.intel.com>
 *         Artur Kloniecki <arturx.kloniecki@linux.intel.com>
 *         Karol Trzcinski <karolx.trzcinski@linux.intel.com>
 */

/*
 * Testbench copy of SOF src/include/sof/trace/trace.h (and trace-host.h),
 * from SOF 7166e3f86: the same API, a host implementation that prints the
 * trace messages to stderr up to the testbench trace level.
 */

#ifndef __SOF_TRACE_TRACE_H__
#define __SOF_TRACE_TRACE_H__

#ifndef RELATIVE_FILE
#error "This file requires RELATIVE_FILE to be defined. "\
	"Add it to CMake's target with sof_append_relative_path_definitions."
#endif

#include <sof/lib/uuid.h>
#include <user/trace.h>
#include <zephyr/logging/log.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/time.h>

/* the trace level of the testbench, set with its -d option */
extern int host_trace_level;

#define _TRACE_INV_ID		-1

#define _log_message(level, ctx, id_1, id_2, format, ...)			\
do {										\
	(void)(ctx);								\
	(void)(id_1);								\
	(void)(id_2);								\
	if ((level) <= host_trace_level) {					\
		static const char slevel[5][4] = {"dis", "err", "wrn", "inf", "dbg"}; \
		/* not a literal: the messages are written for 32-bit DSPs */	\
		const char *msg = "(%s:%d) " format "\n";			\
		struct timeval tv;						\
										\
		gettimeofday(&tv, NULL);					\
		fprintf(stderr, "trace: [%ld.%6.6ld] <%s> ", tv.tv_sec,	\
			tv.tv_usec, slevel[level]);				\
		fprintf(stderr, msg, strrchr(__FILE__, '/') + 1, __LINE__,	\
			##__VA_ARGS__);						\
	}									\
} while (0)

/* tracing from a device: component, pipeline, buffer */
#define trace_dev_err(get_ctx_m, get_id_m, get_subid_m, dev, fmt, ...)	\
	_log_message(LOG_LEVEL_CRITICAL, get_ctx_m(dev), get_id_m(dev),	\
		     get_subid_m(dev), fmt, ##__VA_ARGS__)
#define trace_dev_warn(get_ctx_m, get_id_m, get_subid_m, dev, fmt, ...)	\
	_log_message(LOG_LEVEL_WARNING, get_ctx_m(dev), get_id_m(dev),	\
		     get_subid_m(dev), fmt, ##__VA_ARGS__)
#define trace_dev_info(get_ctx_m, get_id_m, get_subid_m, dev, fmt, ...)	\
	_log_message(LOG_LEVEL_INFO, get_ctx_m(dev), get_id_m(dev),	\
		     get_subid_m(dev), fmt, ##__VA_ARGS__)
#define trace_dev_dbg(get_ctx_m, get_id_m, get_subid_m, dev, fmt, ...)	\
	_log_message(LOG_LEVEL_VERBOSE, get_ctx_m(dev), get_id_m(dev),	\
		     get_subid_m(dev), fmt, ##__VA_ARGS__)

/* tracing from the infrastructure */
#define tr_err(ctx, fmt, ...) \
	_log_message(LOG_LEVEL_CRITICAL, ctx, _TRACE_INV_ID, _TRACE_INV_ID, fmt, ##__VA_ARGS__)
#define tr_warn(ctx, fmt, ...) \
	_log_message(LOG_LEVEL_WARNING, ctx, _TRACE_INV_ID, _TRACE_INV_ID, fmt, ##__VA_ARGS__)
#define tr_info(ctx, fmt, ...) \
	_log_message(LOG_LEVEL_INFO, ctx, _TRACE_INV_ID, _TRACE_INV_ID, fmt, ##__VA_ARGS__)
#define tr_dbg(ctx, fmt, ...) \
	_log_message(LOG_LEVEL_VERBOSE, ctx, _TRACE_INV_ID, _TRACE_INV_ID, fmt, ##__VA_ARGS__)

struct tr_ctx {
	const struct sof_uuid_entry *uuid_p;	/**< UUID pointer, use SOF_UUID() to init */
	uint32_t level;				/**< Default log level */
};

#define DECLARE_TR_CTX(ctx_name, uuid, default_log_level)	\
	struct tr_ctx ctx_name = {				\
		.uuid_p = uuid,					\
		.level = default_log_level,			\
	}

#endif /* __SOF_TRACE_TRACE_H__ */
