/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 *         Keyon Jie <yang.jie@linux.intel.com>
 */

/* The testbench host platform */

#ifndef __PLATFORM_PLATFORM_H__
#define __PLATFORM_PLATFORM_H__

#include <stdint.h>

struct sof;

/* free the host IPC state and drop the messages that were never sent */
void host_ipc_free(struct sof *sof);

/*
 * The error of the SET_PIPELINE_STATE trigger tasks that ran since the last
 * call, which the reply of the message could not include: the tasks run at
 * the next LL tick. IPC4_PIPELINE_STATE_NOT_SET, or 0.
 */
uint32_t tb_ipc_delayed_error(void);

#endif /* __PLATFORM_PLATFORM_H__ */
