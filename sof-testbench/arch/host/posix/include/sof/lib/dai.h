/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 *         Keyon Jie <yang.jie@linux.intel.com>
 */

/**
 * \file posix/include/sof/lib/dai.h
 * \brief DAI drivers: none on the host
 * \author Liam Girdwood <liam.r.girdwood@linux.intel.com>
 * \author Keyon Jie <yang.jie@linux.intel.com>
 */

#ifndef __SOF_LIB_DAI_H__
#define __SOF_LIB_DAI_H__

#include <stdint.h>

/*
 * The testbench has no DAI drivers: file.c stands in for the DAIs. What SOF
 * modules use from here is the DAI timestamp data returned by the
 * dai_ts_get() endpoint op (asrc drift tracking).
 */

struct timestamp_data {
	uint64_t walclk; /* Wall clock */
	uint64_t sample; /* Sample count */
	uint32_t walclk_rate; /* Rate in Hz, e.g. 19200000 */
};

#endif /* __SOF_LIB_DAI_H__ */
