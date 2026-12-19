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

struct sof;

/* free the host IPC state and drop the messages that were never sent */
void host_ipc_free(struct sof *sof);

#endif /* __PLATFORM_PLATFORM_H__ */
