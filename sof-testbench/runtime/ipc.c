// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2018-2026 Intel Corporation. All rights reserved.
//
// Author: Seppo Ingalsuo <seppo.ingalsuo@linux.intel.com>
//         Liam Girdwood <liam.r.girdwood@linux.intel.com>
//         Keyon Jie <yang.jie@linux.intel.com>
//         Ranjani Sridharan <ranjani.sridharan@linux.intel.com>

/*
 * Host IPC of the testbench.
 *
 * The testbench is both the host driver and the DSP. It writes an IPC4
 * message and its payload to ipc->comp_data and calls ipc_cmd(), which
 * performs it with the topology operations of the host runtime (graph.c)
 * and writes the reply back to ipc->comp_data. This file also provides the
 * IPC services SOF modules call: messages to the host, compound message
 * accounting and resource notifications.
 *
 * All IPC runs in the testbench thread, which can reach every core.
 */

#include <rtos/alloc.h>
#include <rtos/spinlock.h>
#include <sof/audio/component_ext.h>
#include <sof/ipc/common.h>
#include <sof/ipc/ipc_reply.h>
#include <sof/ipc/msg.h>
#include <sof/ipc/topology.h>
#include <sof/lib/uuid.h>
#include <sof/list.h>
#include <sof/trace/trace.h>
#include <ipc/topology.h>
#include <ipc4/error_status.h>
#include <ipc4/handler.h>
#include <ipc4/module.h>
#include <ipc4/notification.h>
#include <ipc4/pipeline.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <platform/platform.h>
#include <platform/lib/mailbox.h>

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "graph.h"

LOG_MODULE_REGISTER(ipc, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(ipc);

DECLARE_TR_CTX(ipc_tr, SOF_UUID(ipc_uuid), LOG_LEVEL_INFO);

/* state of the message being handled */
static struct {
	atomic_t delayed_reply;		/* pipeline tasks the reply waits for */
	uint32_t delayed_error;		/* error reported by a pipeline task */
	uint32_t type;			/* message type */
} tb_msg;

int ipc_init(struct sof *sof)
{
	struct ipc *ipc;

	ipc = rzalloc(SOF_MEM_FLAG_USER | SOF_MEM_FLAG_COHERENT, sizeof(*ipc));
	if (!ipc)
		return -ENOMEM;

	ipc->comp_data = rzalloc(SOF_MEM_FLAG_USER | SOF_MEM_FLAG_COHERENT,
				 SOF_IPC_MSG_MAX_SIZE);
	if (!ipc->comp_data) {
		rfree(ipc);
		return -ENOMEM;
	}

	list_init(&ipc->msg_list);
	list_init(&ipc->comp_list);
	sof->ipc = ipc;

	return 0;
}

void host_ipc_free(struct sof *sof)
{
	struct ipc *ipc = sof->ipc;

	/* drop the messages that were never sent */
	while (!list_is_empty(&ipc->msg_list))
		ipc_send_queued_msg();

	rfree(ipc->comp_data);
	rfree(ipc);
	sof->ipc = NULL;
}

/*
 * Messages to the host. Nothing reads them in the testbench: a sent message
 * is dropped, after its callback has run.
 */

void z_impl_ipc_msg_send(struct ipc_msg *msg, void *data, bool high_priority)
{
	struct ipc *ipc = ipc_get();
	k_spinlock_key_t key;

	key = k_spin_lock(&ipc->lock);

	/* copy mailbox data to message if not already copied */
	if (data && msg->tx_size > 0 && msg->tx_size <= SOF_IPC_MSG_MAX_SIZE &&
	    msg->tx_data != data)
		memcpy(msg->tx_data, data, msg->tx_size);

	/* critical notifications are sent right away */
	if (!high_priority && list_is_empty(&msg->list))
		list_item_append(&msg->list, &ipc->msg_list);

	k_spin_unlock(&ipc->lock, key);
}

void z_impl_ipc_msg_list_remove(struct ipc_msg *msg)
{
	struct ipc *ipc = ipc_get();
	k_spinlock_key_t key;

	key = k_spin_lock(&ipc->lock);
	list_item_del(&msg->list);
	k_spin_unlock(&ipc->lock, key);
}

void ipc_send_queued_msg(void)
{
	struct ipc *ipc = ipc_get();
	struct ipc_msg *msg;
	k_spinlock_key_t key;

	key = k_spin_lock(&ipc->lock);

	if (!list_is_empty(&ipc->msg_list)) {
		msg = list_first_item(&ipc->msg_list, struct ipc_msg, list);
		list_item_del(&msg->list);
		if (msg->callback)
			msg->callback(msg);
	}

	k_spin_unlock(&ipc->lock, key);
}

bool z_impl_send_resource_notif(uint32_t resource_id, uint32_t event_type,
				uint32_t resource_type, void *data, uint32_t data_size)
{
	tr_dbg(&ipc_tr, "resource %#x type %u event %u", resource_id, resource_type,
	       event_type);

	return true;
}

/*
 * Compound messages: SET_PIPELINE_STATE replies when the pipeline tasks have
 * run. The testbench runs the schedulers itself after each message, so it
 * does not wait for them.
 */

void z_impl_ipc_compound_pre_start(int msg_id)
{
	atomic_add(&tb_msg.delayed_reply, 1);
}

void z_impl_ipc_compound_post_start(uint32_t msg_id, int ret, bool delayed)
{
	if (ret) {
		tr_err(&ipc_tr, "failed to process msg %u status %d", msg_id, ret);
		atomic_set(&tb_msg.delayed_reply, 0);
		return;
	}

	/* decrease counter if it is not scheduled by another thread */
	if (!delayed)
		atomic_sub(&tb_msg.delayed_reply, 1);
}

int z_impl_ipc_wait_for_compound_msg(void)
{
	atomic_set(&tb_msg.delayed_reply, 0);
	return IPC4_SUCCESS;
}

void z_impl_ipc_msg_reply(struct sof_ipc_reply *reply)
{
	if (!atomic_get(&tb_msg.delayed_reply)) {
		tr_err(&ipc_tr, "unexpected delayed reply");
		return;
	}

	atomic_sub(&tb_msg.delayed_reply, 1);

	/* error reported in delayed pipeline task */
	if (reply->error < 0 && tb_msg.type == SOF_IPC4_GLB_SET_PIPELINE_STATE)
		tb_msg.delayed_error = IPC4_PIPELINE_STATE_NOT_SET;
}

/*
 * Module drivers. There is no firmware manifest on the host: the testbench
 * appends the UUID of the module to its INIT_INSTANCE payload instead.
 */

static const struct comp_driver *tb_ipc_get_drv(const void *uuid)
{
	struct comp_driver_list *drivers = comp_drivers_get();
	struct comp_driver_info *info;
	struct list_item *clist;

	list_for_item(clist, &drivers->list) {
		info = container_of(clist, struct comp_driver_info, list);
		if (!memcmp(info->drv->uid, uuid, UUID_SIZE))
			return info->drv;
	}

	tr_err(&ipc_tr, "no driver for UUID %pU", uuid);
	return NULL;
}

/*
 * IPC4 messages
 */

/* the payload of a message follows its two header words in ipc->comp_data */
static void *tb_ipc4_payload(void)
{
	return (char *)ipc_get()->comp_data + sizeof(struct ipc4_message_request);
}

static int tb_ipc4_init_module(struct ipc4_message_request *in)
{
	const struct ipc4_module_init_instance *init = (struct ipc4_module_init_instance *)in;
	uint32_t size = init->extension.r.param_block_size * sizeof(uint32_t);
	const unsigned char *data = tb_ipc4_payload();
	const struct comp_driver *drv;

	if (size < sizeof(struct sof_uuid) || size > MAILBOX_HOSTBOX_SIZE)
		return IPC4_MOD_NOT_INITIALIZED;

	/* the module configuration is followed by the module UUID */
	size -= sizeof(struct sof_uuid);
	drv = tb_ipc_get_drv(data + size);
	if (!drv)
		return IPC4_MOD_NOT_INITIALIZED;

	return tb_graph_module_new(init, drv, data, size);
}

static int tb_ipc4_glb_message(struct ipc4_message_request *in)
{
	switch (in->primary.r.type) {
	case SOF_IPC4_GLB_CREATE_PIPELINE:
		return tb_graph_pipeline_new((struct ipc4_pipeline_create *)in);
	case SOF_IPC4_GLB_DELETE_PIPELINE:
		return tb_graph_pipeline_free(((struct ipc4_pipeline_delete *)in)->primary.r.instance_id);
	case SOF_IPC4_GLB_SET_PIPELINE_STATE:
		return tb_graph_set_pipeline_state((struct ipc4_pipeline_set_state *)in,
						   tb_ipc4_payload());
	default:
		tr_err(&ipc_tr, "unsupported global message type %u", (uint32_t)in->primary.r.type);
		return IPC4_UNAVAILABLE;
	}
}

static int tb_ipc4_module_message(struct ipc4_message_request *in, uint32_t *reply_ext)
{
	struct ipc4_module_bind_unbind *bu = (struct ipc4_module_bind_unbind *)in;
	struct ipc4_module_delete_instance *del = (struct ipc4_module_delete_instance *)in;
	struct ipc4_module_large_config *cfg = (struct ipc4_module_large_config *)in;

	switch (in->primary.r.type) {
	case SOF_IPC4_MOD_INIT_INSTANCE:
		return tb_ipc4_init_module(in);
	case SOF_IPC4_MOD_CONFIG_GET:
		return tb_graph_module_config((struct ipc4_module_config *)in, false, reply_ext);
	case SOF_IPC4_MOD_CONFIG_SET:
		return tb_graph_module_config((struct ipc4_module_config *)in, true, reply_ext);
	case SOF_IPC4_MOD_LARGE_CONFIG_GET:
		/* the reply data follows the reply header words */
		return tb_graph_large_config_get(cfg, tb_ipc4_payload(), reply_ext);
	case SOF_IPC4_MOD_LARGE_CONFIG_SET:
		return tb_graph_large_config_set(cfg, tb_ipc4_payload());
	case SOF_IPC4_MOD_BIND:
		return tb_graph_bind(bu);
	case SOF_IPC4_MOD_UNBIND:
		return tb_graph_unbind(bu);
	case SOF_IPC4_MOD_DELETE_INSTANCE:
		if (tb_graph_module_free(IPC4_COMP_ID(del->primary.r.module_id,
						      del->primary.r.instance_id)) < 0)
			return IPC4_INVALID_RESOURCE_ID;
		return IPC4_SUCCESS;
	case SOF_IPC4_MOD_ENTER_MODULE_RESTORE:
	case SOF_IPC4_MOD_EXIT_MODULE_RESTORE:
		return IPC4_UNAVAILABLE;
	default:
		return IPC4_UNKNOWN_MESSAGE_TYPE;
	}
}

void ipc_cmd(struct ipc_cmd_hdr *hdr)
{
	struct ipc *ipc = ipc_get();
	/* a copy: the reply data of some messages overwrites the request */
	struct ipc4_message_request in = *(struct ipc4_message_request *)ipc->comp_data;
	struct ipc4_message_reply reply = {{0}};
	uint32_t reply_ext = in.extension.dat;
	int err;

	tr_info(&ipc_tr, "rx\t: %#x|%#x", in.primary.dat, in.extension.dat);

	atomic_set(&tb_msg.delayed_reply, 0);
	tb_msg.delayed_error = 0;
	tb_msg.type = in.primary.r.type;

	switch (in.primary.r.msg_tgt) {
	case SOF_IPC4_MESSAGE_TARGET_FW_GEN_MSG:
		err = tb_ipc4_glb_message(&in);
		break;
	case SOF_IPC4_MESSAGE_TARGET_MODULE_MSG:
		err = tb_ipc4_module_message(&in, &reply_ext);
		break;
	default:
		err = IPC4_UNKNOWN_MESSAGE_TYPE;
		break;
	}
	if (err)
		tr_err(&ipc_tr, "ipc4: %#x|%#x failed with err %d", in.primary.dat,
		       in.extension.dat, err);

	if (in.primary.r.rsp != SOF_IPC4_MESSAGE_DIR_MSG_REQUEST)
		return;

	if (ipc_wait_for_compound_msg() != 0)
		err = IPC4_FAILURE;

	reply.primary.r.rsp = SOF_IPC4_MESSAGE_DIR_MSG_REPLY;
	reply.primary.r.msg_tgt = in.primary.r.msg_tgt;
	reply.primary.r.type = in.primary.r.type;
	reply.primary.r.status = tb_msg.delayed_error ? tb_msg.delayed_error : err;
	reply.extension.dat = reply_ext;

	tr_dbg(&ipc_tr, "tx-reply\t: %#x|%#x", reply.primary.dat, reply.extension.dat);
	memcpy(ipc->comp_data, &reply, sizeof(reply));
}
