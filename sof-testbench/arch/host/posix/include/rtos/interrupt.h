/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Janusz Jankowski <janusz.jankowski@linux.intel.com>
 */

/*
 * Interrupts. The host has none: disabling the local interrupts has no
 * effect, the testbench core threads lock the data they share.
 */

#ifndef __SOF_DRIVERS_INTERRUPT_H__
#define __SOF_DRIVERS_INTERRUPT_H__

#define irq_local_disable(flags)	do { (flags) = 0; } while (0)
#define irq_local_enable(flags)		do { (void)(flags); } while (0)

#endif /* __SOF_DRIVERS_INTERRUPT_H__ */
