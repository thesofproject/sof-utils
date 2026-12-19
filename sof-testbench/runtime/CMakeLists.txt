# SPDX-License-Identifier: BSD-3-Clause

# The host runtime of the testbench: it runs the SOF modules without the
# SOF firmware infrastructure.
add_local_sources(sof
	ipc.c
	graph.c
	buffer.c
	component.c
	pipeline.c
	module.c
	gateway.c
)

# the private headers of the SOF copier, for its gateway stubs
target_include_directories(sof PRIVATE ${SOF_SRC_DIR}/src/audio)
