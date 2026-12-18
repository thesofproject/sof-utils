/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2026 Intel Corporation. All rights reserved.
 */

/* Topology operations of the testbench host runtime, see graph.c */

#ifndef __TB_RUNTIME_GRAPH_H__
#define __TB_RUNTIME_GRAPH_H__

#include <stdbool.h>
#include <stdint.h>

struct comp_driver;
struct ipc4_module_bind_unbind;
struct ipc4_module_config;
struct ipc4_module_init_instance;
struct ipc4_module_large_config;
struct ipc4_pipeline_create;
struct ipc4_pipeline_set_state;
struct ipc4_pipeline_set_state_data;

int tb_graph_pipeline_new(const struct ipc4_pipeline_create *desc);
int tb_graph_pipeline_free(uint32_t pipeline_id);
int tb_graph_set_pipeline_state(const struct ipc4_pipeline_set_state *state,
				const struct ipc4_pipeline_set_state_data *ppl_data);

int tb_graph_module_new(const struct ipc4_module_init_instance *init,
			const struct comp_driver *drv, const unsigned char *data, uint32_t size);
int tb_graph_module_free(uint32_t comp_id);
int tb_graph_bind(const struct ipc4_module_bind_unbind *bu);
int tb_graph_unbind(const struct ipc4_module_bind_unbind *bu);

int tb_graph_module_config(const struct ipc4_module_config *config, bool set,
			   uint32_t *reply_ext);
int tb_graph_large_config_set(const struct ipc4_module_large_config *config,
			      const unsigned char *data);
int tb_graph_large_config_get(const struct ipc4_module_large_config *config,
			      unsigned char *data, uint32_t *reply_ext);

#endif /* __TB_RUNTIME_GRAPH_H__ */
