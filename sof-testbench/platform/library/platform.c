// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2020 Google Inc. All rights reserved.
//
// Author: Curtis Malainey <cujomalainey@chromium.org>

#include <platform/lib/mailbox.h>
#include <stdint.h>

static uint8_t mailbox[MAILBOX_DSPBOX_SIZE +
		       MAILBOX_HOSTBOX_SIZE +
		       MAILBOX_EXCEPTION_SIZE +
		       MAILBOX_DEBUG_SIZE +
		       MAILBOX_STREAM_SIZE +
		       MAILBOX_TRACE_SIZE];

uint8_t *get_library_mailbox()
{
	return mailbox;
}
