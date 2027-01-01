// SPDX-License-Identifier: GPL-2.0
// Guest-only virtual queues. No physical addresses, DMA or vehicle responses.
#include <linux/compat.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/mm.h>
#include <linux/mutex.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/wait.h>

#define CAPACITY (64 * 1024)
struct packet { u32 offset, length, timeout; };
struct queue {
    struct miscdevice dev;
    void *buffer;
    bool writer;
    atomic_t opened, mapped, allocated, pending, sent, delivered, received;
    struct mutex lock;
    wait_queue_head_t wait;
};

static const struct file_operations ops;
#define QUEUE(label, tx) { .dev = { .minor = MISC_DYNAMIC_MINOR, .name = label, .fops = &ops, .mode = 0600 }, .writer = tx }
static struct queue queues[] = {
    QUEUE("HiSIP_MPU_to_IPU1_Queue", true),
    QUEUE("HiSIP_IPU1_to_MPU_Queue", false),
    QUEUE("HiSIP_MPU_to_IPU2_Queue", true),
    QUEUE("HiSIP_IPU2_to_MPU_Queue", false),
};

static struct queue *queue_of(struct file *file)
{
    return container_of(file->private_data, struct queue, dev);
}

static int map_queue(struct file *file, struct vm_area_struct *vma)
{
    struct queue *q = queue_of(file);
    int ret;
    if (vma->vm_pgoff || vma->vm_end - vma->vm_start != CAPACITY ||
        !(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_EXEC))
        return -EINVAL;
    vma->vm_flags &= ~VM_MAYEXEC;
    ret = remap_vmalloc_range(vma, q->buffer, 0);
    if (!ret)
        atomic_inc(&q->mapped);
    return ret;
}

static long wait_ticks(u32 timeout)
{
    return timeout == U32_MAX ? MAX_SCHEDULE_TIMEOUT : msecs_to_jiffies(timeout);
}

static long command(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct queue *q = queue_of(file);
    void __user *ptr = (void __user *)arg;
    struct packet msg;
    long ret;
    switch (cmd) {
    case 0x80046501: return put_user((u32)CAPACITY, (u32 __user *)ptr);
    case 0x6502:
    case 0x6503:
        if ((cmd == 0x6503) != q->writer)
            return -EINVAL;
        atomic_inc(&q->opened);
        return 0;
    case 0x6508:
    case 0x6509:
        return 0;
    case 0xc0046504: // Allocate one bounded TX slot.
        if (!q->writer || copy_from_user(&msg, ptr, sizeof(msg)))
            return -EFAULT;
        if (!msg.length || msg.length > CAPACITY)
            return -EMSGSIZE;
        ret = wait_event_interruptible_timeout(q->wait,
            !atomic_read(&q->pending) && !atomic_read(&q->allocated),
            wait_ticks(msg.timeout));
        if (ret < 0)
            return ret;
        if (!ret || atomic_cmpxchg(&q->allocated, 0, msg.length))
            return -ETIMEDOUT;
        if (put_user((u32)0, (u32 __user *)ptr)) {
            atomic_set(&q->allocated, 0);
            return -EFAULT;
        }
        return 0;
    case 0x40046505: // Publish only the notification. Payload stays in guest RAM.
        if (!q->writer || copy_from_user(&msg, ptr, sizeof(msg)))
            return -EFAULT;
        if (msg.offset || !msg.length || msg.length > atomic_read(&q->allocated))
            return -EINVAL;
        mutex_lock(&q->lock);
        if (atomic_read(&q->pending) || msg.length > atomic_read(&q->allocated)) {
            mutex_unlock(&q->lock);
            return -EBUSY;
        }
        atomic_set(&q->pending, msg.length);
        atomic_set(&q->allocated, 0);
        atomic_inc(&q->sent);
        mutex_unlock(&q->lock);
        return 0;
    case 0x80046506: // Wait for a peer to supply a mapped RX slot.
        if (q->writer || copy_from_user(&msg, ptr, sizeof(msg)))
            return -EFAULT;
        atomic_inc(&q->received);
        ret = wait_event_interruptible_timeout(q->wait, atomic_read(&q->pending) > 0,
                                               wait_ticks(msg.timeout));
        if (ret <= 0)
            return ret ? ret : -ETIMEDOUT;
        mutex_lock(&q->lock);
        msg.offset = 0;
        msg.length = atomic_read(&q->pending);
        if (!msg.length || atomic_read(&q->allocated))
            ret = -EAGAIN;
        else if (copy_to_user(ptr, &msg, sizeof(msg)))
            ret = -EFAULT;
        else {
            atomic_set(&q->allocated, msg.length);
            atomic_set(&q->pending, 0);
            ret = 0;
        }
        mutex_unlock(&q->lock);
        return ret;
    case 0x40046507:
        if (q->writer || get_user(msg.offset, (u32 __user *)ptr))
            return -EFAULT;
        if (msg.offset || !atomic_xchg(&q->allocated, 0))
            return -EINVAL;
        atomic_inc(&q->delivered);
        return 0;
    default:
        return -ENOTTY;
    }
}

static const struct file_operations ops = {
    .owner = THIS_MODULE, .mmap = map_queue,
    .unlocked_ioctl = command, .compat_ioctl = compat_ptr_ioctl,
};

static ssize_t state_show(struct device *dev, struct device_attribute *attr, char *buf)
{
    struct queue *q = container_of(dev_get_drvdata(dev), struct queue, dev);
    ssize_t n;
    mutex_lock(&q->lock);
    n = sysfs_emit(buf, "%d %d %d %d %d %d\n", atomic_read(&q->mapped),
        atomic_read(&q->opened), atomic_read(&q->sent), atomic_read(&q->pending),
        atomic_read(&q->delivered), atomic_read(&q->received));
    mutex_unlock(&q->lock);
    return n;
}

static ssize_t state_store(struct device *dev, struct device_attribute *attr,
                           const char *buf, size_t count)
{
    struct queue *q = container_of(dev_get_drvdata(dev), struct queue, dev);
    unsigned int seq;
    mutex_lock(&q->lock);
    if (!q->writer) {
        // Only the isolated preflight may seed a slot, before a client opens it.
        static const char probe[] = "lab-rx";
        if (!sysfs_streq(buf, "probe") || atomic_read(&q->opened) ||
            atomic_read(&q->pending) || atomic_read(&q->received))
            goto invalid;
        memcpy(q->buffer, probe, sizeof(probe));
        atomic_set(&q->pending, sizeof(probe));
    } else {
        if (kstrtouint(buf, 10, &seq) || seq != atomic_read(&q->sent) ||
            !atomic_xchg(&q->pending, 0))
            goto invalid;
        atomic_inc(&q->delivered);
    }
    mutex_unlock(&q->lock);
    wake_up_interruptible(&q->wait);
    return count;
invalid:
    mutex_unlock(&q->lock);
    return -EINVAL;
}
static DEVICE_ATTR_RW(state);

static void clear_queues(void)
{
    int i;
    for (i = 0; i < ARRAY_SIZE(queues); i++) {
        struct queue *q = &queues[i];
        if (q->dev.this_device) {
            device_remove_file(q->dev.this_device, &dev_attr_state);
            misc_deregister(&q->dev);
        }
        vfree(q->buffer);
    }
}

static int __init register_queues(void)
{
    int i, ret = -ENOMEM;
    for (i = 0; i < ARRAY_SIZE(queues); i++) {
        struct queue *q = &queues[i];
        mutex_init(&q->lock);
        init_waitqueue_head(&q->wait);
        q->buffer = vmalloc_user(CAPACITY);
        if (!q->buffer) { ret = -ENOMEM; goto fail; }
        ret = misc_register(&q->dev);
        if (ret) { q->dev.this_device = NULL; goto fail; }
        ret = device_create_file(q->dev.this_device, &dev_attr_state);
        if (ret) goto fail;
    }
    return 0;
fail:
    clear_queues();
    return ret;
}
module_init(register_queues);
module_exit(clear_queues);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Offline P3853 EasyLink queue transport for ARM64 QEMU");
