// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * The host and DAI gateways of the SOF copier module. The host has neither
 * host DMA nor DAIs: the testbench file component takes the place of the
 * host and DAI copiers of a topology, so a gateway copier fails to create.
 */

#include <rtos/alloc.h>
#include <sof/audio/component_ext.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/ipc/topology.h>

#include <sof/lib/dai.h>

#include <copier/copier.h>
#include <copier/dai_copier.h>
#include <copier/host_copier.h>

#include <errno.h>
#include <stdint.h>

int host_common_new(struct host_data *hd, struct comp_dev *dev,
		    const struct ipc_config_host *ipc_host, uint32_t config_id)
{
	return -ENODEV;
}

void host_common_free(struct host_data *hd) {}

int host_common_prepare(struct host_data *hd)
{
	return -ENODEV;
}

void host_common_reset(struct host_data *hd, uint16_t state) {}

int host_common_trigger(struct host_data *hd, struct comp_dev *dev, int cmd)
{
	return -ENODEV;
}

int host_common_params(struct host_data *hd, struct comp_dev *dev,
		       struct sof_ipc_stream_params *params, notifier_callback_t cb)
{
	return -ENODEV;
}

void host_common_update(struct host_data *hd, struct comp_dev *dev, uint32_t bytes) {}

void host_common_one_shot(struct host_data *hd, uint32_t bytes) {}

int dai_common_new(struct dai_data *dd, struct comp_dev *dev,
		   const struct ipc_config_dai *dai_cfg)
{
	return -ENODEV;
}

void dai_common_free(struct dai_data *dd) {}

int dai_common_config_prepare(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

int dai_common_prepare(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

void dai_common_reset(struct dai_data *dd, struct comp_dev *dev) {}

int dai_common_trigger(struct dai_data *dd, struct comp_dev *dev, int cmd)
{
	return -ENODEV;
}

int dai_common_position(struct dai_data *dd, struct comp_dev *dev,
			struct sof_ipc_stream_posn *posn)
{
	return -ENODEV;
}

int dai_common_params(struct dai_data *dd, struct comp_dev *dev,
		      struct sof_ipc_stream_params *params)
{
	return -ENODEV;
}

int dai_common_copy(struct dai_data *dd, struct comp_dev *dev, pcm_converter_func *converter)
{
	return -ENODEV;
}

int dai_common_ts_config_op(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

int dai_common_ts_start(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

int dai_common_ts_stop(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

int dai_common_ts_get(struct dai_data *dd, struct comp_dev *dev, struct timestamp_data *tsd)
{
	return -ENODEV;
}

int dai_common_get_hw_params(struct dai_data *dd, struct comp_dev *dev,
			     struct sof_ipc_stream_params *params, int dir)
{
	return -ENODEV;
}

int dai_config(struct dai_data *dd, struct comp_dev *dev, struct ipc_config_dai *common_config,
	       const void *spec_config)
{
	return -ENODEV;
}

int ipc4_find_dma_config(struct ipc_config_dai *dai, uint8_t *data_buffer, uint32_t size)
{
	return -ENODEV;
}

int ipc4_find_all_dma_configs_tlvs_only(struct ipc_config_dai *dai, uint8_t *data_buffer,
					size_t size)
{
	return -ENODEV;
}
