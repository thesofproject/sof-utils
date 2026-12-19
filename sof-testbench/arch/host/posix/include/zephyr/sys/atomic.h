/* SPDX-License-Identifier: BSD-3-Clause */
/*
 * Copyright(c) 2026 Intel Corporation. All rights reserved.
 *
 * Stub for <zephyr/sys/atomic.h> used by the non-Zephyr host builds (the host
 * library and the testbench), which compile the shared code against
 * posix/include. Zephyr builds, native_sim included, use the Zephyr header.
 *
 * The functions have the Zephyr names and return values: atomic_set(),
 * atomic_add() and atomic_sub() return the previous value.
 */

#ifndef __POSIX_ZEPHYR_SYS_ATOMIC_H__
#define __POSIX_ZEPHYR_SYS_ATOMIC_H__

#include <stdint.h>

typedef struct {
	volatile int32_t value;
} atomic_t;

#if defined __GNUC__ && !defined __XCC__

static inline int32_t arch_atomic_read(const atomic_t *a)
{
	return __atomic_load_n(&a->value, __ATOMIC_SEQ_CST);
}

/* The swap, add and sub functions return the previous value, like Zephyr */
static inline int32_t arch_atomic_swap(atomic_t *a, int32_t value)
{
	return __atomic_exchange_n(&a->value, value, __ATOMIC_SEQ_CST);
}

static inline int32_t arch_atomic_add(atomic_t *a, int32_t value)
{
	return __atomic_fetch_add(&a->value, value, __ATOMIC_SEQ_CST);
}

static inline int32_t arch_atomic_sub(atomic_t *a, int32_t value)
{
	return __atomic_fetch_sub(&a->value, value, __ATOMIC_SEQ_CST);
}

#elif defined __XCC__

/* fake locking: obviously this does nothing, and provides no real locking */
#define lock() do {} while (0)
#define unlock() do {} while (0)

/* Fake atomic functions for xt-run static single-thread testbench */

static inline int32_t arch_atomic_read(const atomic_t *a)
{
	return a->value;
}

static inline int32_t arch_atomic_swap(atomic_t *a, int32_t value)
{
	int32_t tmp;

	lock();
	tmp = a->value;
	a->value = value;
	unlock();
	return tmp;
}

static inline int32_t arch_atomic_add(atomic_t *a, int32_t value)
{
	int32_t tmp;

	lock();
	tmp = a->value;
	a->value += value;
	unlock();
	return tmp;
}

static inline int32_t arch_atomic_sub(atomic_t *a, int32_t value)
{
	int32_t tmp;

	lock();
	tmp = a->value;
	a->value -= value;
	unlock();
	return tmp;
}

#else

#error "Not gcc, not xt-xcc"

#endif
#include <stdint.h>

typedef int32_t atomic_val_t;

static inline atomic_val_t atomic_get(const atomic_t *target)
{
	return arch_atomic_read(target);
}

static inline atomic_val_t atomic_set(atomic_t *target, atomic_val_t value)
{
	return arch_atomic_swap(target, value);
}

static inline atomic_val_t atomic_add(atomic_t *target, atomic_val_t value)
{
	return arch_atomic_add(target, value);
}

static inline atomic_val_t atomic_sub(atomic_t *target, atomic_val_t value)
{
	return arch_atomic_sub(target, value);
}

#endif /* __POSIX_ZEPHYR_SYS_ATOMIC_H__ */
