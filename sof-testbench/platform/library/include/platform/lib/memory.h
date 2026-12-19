/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2018 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 */

/* The memory layout of the testbench host platform */

#ifndef __PLATFORM_LIB_MEMORY_H__
#define __PLATFORM_LIB_MEMORY_H__

/* host memory is coherent, align to pointers */
#define PLATFORM_DCACHE_ALIGN	sizeof(void *)

#endif /* __PLATFORM_LIB_MEMORY_H__ */
