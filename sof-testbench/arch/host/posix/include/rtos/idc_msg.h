/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2019 Intel Corporation. All rights reserved.
 *
 * Author: Tomasz Lauda <tomasz.lauda@linux.intel.com>
 */

/*
 * Inter-DSP communication messages, which SOF uses to run a component on
 * another core. On the host every core is a thread of the same process,
 * so a component is run directly and nothing is sent.
 */

#ifndef __POSIX_RTOS_IDC_MSG_H__
#define __POSIX_RTOS_IDC_MSG_H__

#include <stdint.h>

#define IDC_BLOCKING		0
#define IDC_NON_BLOCKING	1

#define IDC_TYPE_SHIFT		24
#define IDC_TYPE_MASK		0x7f
#define IDC_TYPE(x)		(((x) & IDC_TYPE_MASK) << IDC_TYPE_SHIFT)

#define IDC_EXTENSION_MASK	0x3fffffff
#define IDC_EXTENSION(x)	((x) & IDC_EXTENSION_MASK)

#define IDC_MSG_PARAMS		IDC_TYPE(0x5)
#define IDC_MSG_PARAMS_EXT(x)	IDC_EXTENSION(x)
#define IDC_MSG_PREPARE		IDC_TYPE(0x6)
#define IDC_MSG_PREPARE_EXT(x)	IDC_EXTENSION(x)
#define IDC_MSG_TRIGGER		IDC_TYPE(0x7)
#define IDC_MSG_TRIGGER_EXT(x)	IDC_EXTENSION(x)
#define IDC_MSG_RESET		IDC_TYPE(0x8)
#define IDC_MSG_RESET_EXT(x)	IDC_EXTENSION(x)
#define IDC_MSG_BIND		IDC_TYPE(0xD)
#define IDC_MSG_UNBIND		IDC_TYPE(0xE)
#define IDC_MSG_GET_ATTRIBUTE	IDC_TYPE(0xF)
#define IDC_MSG_FREE		IDC_TYPE(0x10)
#define IDC_MSG_FREE_EXT(x)	IDC_EXTENSION(x)

struct idc_msg {
	uint32_t header;	/**< header value */
	uint32_t extension;	/**< extension value */
	uint32_t core;		/**< core id */
	uint32_t size;		/**< payload size in bytes */
	const void *payload;	/**< pointer to payload data */
};

static inline int idc_send_msg(struct idc_msg *msg, uint32_t mode)
{
	return 0;
}

#endif /* __POSIX_RTOS_IDC_MSG_H__ */
