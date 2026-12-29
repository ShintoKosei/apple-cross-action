#ifndef __APPLE_CROSS_STDATOMIC_SHIM_H__
#define __APPLE_CROSS_STDATOMIC_SHIM_H__
#if defined(__OBJC__) && __has_feature(modules)
@import _Builtin_stdatomic;
#endif
#ifndef atomic_thread_fence
typedef _Atomic(_Bool) atomic_bool;
typedef enum __ac_memory_order {
  memory_order_relaxed = __ATOMIC_RELAXED,
  memory_order_consume = __ATOMIC_CONSUME,
  memory_order_acquire = __ATOMIC_ACQUIRE,
  memory_order_release = __ATOMIC_RELEASE,
  memory_order_acq_rel = __ATOMIC_ACQ_REL,
  memory_order_seq_cst = __ATOMIC_SEQ_CST
} memory_order;
#define atomic_init(obj, val) __c11_atomic_init(obj, val)
#define atomic_thread_fence(order) __c11_atomic_thread_fence(order)
#define atomic_signal_fence(order) __c11_atomic_signal_fence(order)
#define atomic_store(obj, desired) __c11_atomic_store(obj, desired, __ATOMIC_SEQ_CST)
#define atomic_store_explicit(obj, desired, order) __c11_atomic_store(obj, desired, order)
#define atomic_load(obj) __c11_atomic_load(obj, __ATOMIC_SEQ_CST)
#define atomic_load_explicit(obj, order) __c11_atomic_load(obj, order)
#define atomic_exchange(obj, desired) __c11_atomic_exchange(obj, desired, __ATOMIC_SEQ_CST)
#define atomic_exchange_explicit(obj, desired, order) __c11_atomic_exchange(obj, desired, order)
#define atomic_compare_exchange_strong(obj, exp, des) __c11_atomic_compare_exchange_strong(obj, exp, des, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)
#define atomic_compare_exchange_strong_explicit(obj, exp, des, s, f) __c11_atomic_compare_exchange_strong(obj, exp, des, s, f)
#define atomic_compare_exchange_weak(obj, exp, des) __c11_atomic_compare_exchange_weak(obj, exp, des, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)
#define atomic_compare_exchange_weak_explicit(obj, exp, des, s, f) __c11_atomic_compare_exchange_weak(obj, exp, des, s, f)
#define atomic_fetch_add(obj, arg) __c11_atomic_fetch_add(obj, arg, __ATOMIC_SEQ_CST)
#define atomic_fetch_sub(obj, arg) __c11_atomic_fetch_sub(obj, arg, __ATOMIC_SEQ_CST)
#endif
#endif
