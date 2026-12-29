#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2020 Intel Corporation. All rights reserved.

amixer -c0 cset name='Analog Playback TDFB track' off
amixer -c0 cset name='Analog Playback TDFB angle set' 90
amixer -c0 cset name='Analog Playback TDFB beam' on
