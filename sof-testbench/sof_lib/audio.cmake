# SPDX-License-Identifier: BSD-3-Clause
#
# The SOF audio code the testbench builds: the modules and the module API
# library they link against. The firmware infrastructure (buffers, pipelines,
# module adapter) is the host runtime in sof-testbench/runtime/.

set(SOF_AUDIO_DIR "${SOF_SRC_DIR}/src/audio")
set(SOF_AUDIO_BIN "${PROJECT_BINARY_DIR}/src/audio")

# module API library
add_local_sources(sof
	"${SOF_AUDIO_DIR}/audio_stream.c"
	"${SOF_AUDIO_DIR}/channel_map.c"
	"${SOF_AUDIO_DIR}/sink_api_helper.c"
	"${SOF_AUDIO_DIR}/source_api_helper.c"
	"${SOF_AUDIO_DIR}/sink_source_utils.c"
)
if(CONFIG_COMP_BLOB)
	add_local_sources(sof "${SOF_AUDIO_DIR}/data_blob.c")
endif()
add_subdirectory("${SOF_AUDIO_DIR}/pcm_converter" "${SOF_AUDIO_BIN}/pcm_converter")

# modules in the module adapter directory
set(SOF_MA_MOD_DIR "${SOF_AUDIO_DIR}/module_adapter/module")
if(CONFIG_COMP_DOLBY_DAX_AUDIO_PROCESSING)
	target_include_directories(sof PRIVATE "${SOF_SRC_DIR}/third_party/include")
	add_local_sources(sof "${SOF_MA_MOD_DIR}/dolby/dax.c"
		"${SOF_MA_MOD_DIR}/dolby/dax_instance_manager.c")
	if(CONFIG_COMP_DOLBY_DAX_AUDIO_PROCESSING_MOCK)
		add_local_sources(sof "${SOF_MA_MOD_DIR}/dolby/dax_mock.c")
	else()
		target_link_libraries(sof PRIVATE m c)
		sof_add_static_library(dax_effect "${SOF_SRC_DIR}/third_party/lib/libdax.a")
	endif()
endif()
if(CONFIG_PASSTHROUGH_CODEC)
	add_local_sources(sof "${SOF_MA_MOD_DIR}/passthrough.c")
endif()
if(CONFIG_WAVES_CODEC)
	add_local_sources(sof "${SOF_MA_MOD_DIR}/waves/waves.c")
	if(CONFIG_WAVES_CODEC_STUB)
		add_local_sources(sof "${SOF_MA_MOD_DIR}/waves/maxx_stub.c")
	else()
		sof_add_static_library(MaxxChrome
			"${SOF_AUDIO_DIR}/module_adapter/lib/release/libMaxxChrome.a")
	endif()
endif()

# modules: Kconfig option and directory
set(SOF_AUDIO_MODULES
	COMP_ARIA aria
	COMP_ASRC asrc
	COMP_COPIER copier
	COMP_CROSSOVER crossover
	COMP_DCBLOCK dcblock
	COMP_DRC drc
	COMP_FIR eq_fir
	COMP_IGO_NR igo_nr
	COMP_IIR eq_iir
	COMP_LEVEL_MULTIPLIER level_multiplier
	COMP_MFCC mfcc
	COMP_MIXER mixer
	COMP_MIXIN_MIXOUT mixin_mixout
	COMP_MULTIBAND_DRC multiband_drc
	COMP_MUX mux
	COMP_PHASE_VOCODER phase_vocoder
	COMP_RTNR rtnr
	COMP_SEL selector
	COMP_SMART_AMP smart_amp
	COMP_SOUND_DOSE sound_dose
	COMP_SRC src
	COMP_STFT_PROCESS stft_process
	COMP_TDFB tdfb
	COMP_TEMPLATE template
	COMP_TENSORFLOW tensorflow
	COMP_TONE tone
	COMP_UP_DOWN_MIXER up_down_mixer
	COMP_VOLUME volume
	COMP_WEBRTC_VAD webrtc_vad
	COMP_WEBRTC_NS webrtc_ns
	COMP_WEBRTC_AEC webrtc_aec
	COMP_WEBRTC_NS2 webrtc_ns2
	COMP_WEBRTC_AGC webrtc_agc
	COMP_WEBRTC_HPF webrtc_hpf
)
list(LENGTH SOF_AUDIO_MODULES n)
math(EXPR last "${n} - 1")
foreach(i RANGE 0 ${last} 2)
	math(EXPR j "${i} + 1")
	list(GET SOF_AUDIO_MODULES ${i} option)
	list(GET SOF_AUDIO_MODULES ${j} dir)
	if(CONFIG_${option})
		add_subdirectory("${SOF_AUDIO_DIR}/${dir}" "${SOF_AUDIO_BIN}/${dir}")
	endif()
endforeach()
if(CONFIG_DTS_CODEC)
	add_subdirectory("${SOF_AUDIO_DIR}/codec" "${SOF_AUDIO_BIN}/codec")
endif()
add_subdirectory("${SOF_AUDIO_DIR}/google" "${SOF_AUDIO_BIN}/google")
add_subdirectory("${SOF_AUDIO_DIR}/nxp" "${SOF_AUDIO_BIN}/nxp")
