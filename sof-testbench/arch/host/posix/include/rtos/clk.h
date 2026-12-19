/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2018 Intel Corporation. All rights reserved.
 *
 * Author: Janusz Jankowski <janusz.jankowski@linux.intel.com>
 */

/*
 * The DSP clocks. The host has none: SOF headers use these in code the
 * testbench does not run, so they are only declared.
 */

#ifndef __SOF_LIB_CLK_H__
#define __SOF_LIB_CLK_H__

#include <stdint.h>

#define CLK_CPU(x)	(x)

uint64_t clock_ms_to_ticks(int clock, uint64_t ms);
uint64_t clock_us_to_ticks(int clock, uint64_t us);
uint64_t clock_ns_to_ticks(int clock, uint64_t ns);

#endif /* __SOF_LIB_CLK_H__ */
