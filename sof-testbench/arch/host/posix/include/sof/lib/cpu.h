/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2018 Intel Corporation. All rights reserved.
 *
 * Author: Tomasz Lauda <tomasz.lauda@linux.intel.com>
 */

/*
 * The cores of the testbench host runtime: each core is a thread, see
 * platform/library/schedule/ll_schedule_pthread.c. The number of cores is
 * set at run time by the platform simulation, if present.
 */

#ifndef __SOF_LIB_CPU_H__
#define __SOF_LIB_CPU_H__

#include <stdbool.h>

#define PLATFORM_PRIMARY_CORE_ID	0

/* the topology parser builds without the SOF configuration */
#ifdef CONFIG_CORE_COUNT
#define HOST_CORE_COUNT		CONFIG_CORE_COUNT
#else
#define HOST_CORE_COUNT		1
#endif

/* the platform simulation, see platform/library/lib/telemetry_sched.c */
int __attribute__((weak)) host_cpu_num_cores(void);
int __attribute__((weak)) host_cpu_enable_core(int id);
void __attribute__((weak)) host_cpu_disable_core(int id);
int __attribute__((weak)) host_cpu_enabled_cores(void);

/* the core of the calling thread */
int arch_cpu_get_id(void);
void host_cpu_set_id(int id);

static inline int arch_cpu_num_cores(void)
{
	if (host_cpu_num_cores)
		return host_cpu_num_cores();
	return HOST_CORE_COUNT;
}

static inline int arch_cpu_enabled_cores(void)
{
	if (host_cpu_enabled_cores)
		return host_cpu_enabled_cores();
	return (1 << HOST_CORE_COUNT) - 1;
}

static inline int cpu_get_id(void)
{
#if HOST_CORE_COUNT == 1
	return 0;
#else
	return arch_cpu_get_id();
#endif
}

/* the testbench IPC thread can reach every core */
static inline bool cpu_is_me(int id)
{
	return true;
}

static inline int cpu_enable_core(int id)
{
	return host_cpu_enable_core ? host_cpu_enable_core(id) : 0;
}

static inline void cpu_disable_core(int id)
{
	if (host_cpu_disable_core)
		host_cpu_disable_core(id);
}

#endif /* __SOF_LIB_CPU_H__ */
