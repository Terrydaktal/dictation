// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>
#include <unordered_map>

#include <sys/inotify.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cstdio>

// Watch the pipe inode without opening a duplicate writer or reading any bytes.
class PipeCompletion
{
public:
    PipeCompletion() : m_fd(inotify_init1(IN_CLOEXEC | IN_NONBLOCK)) {}
    PipeCompletion(const PipeCompletion &) = delete;
    PipeCompletion &operator=(const PipeCompletion &) = delete;
    ~PipeCompletion() { if (m_fd >= 0) close(m_fd); }

    int fd() const { return m_fd; }

    bool watch(int writer)
    {
        struct stat info;
        if (m_fd < 0 || m_pending.size() >= 32 || fstat(writer, &info) != 0 || !S_ISFIFO(info.st_mode)) {
            return false;
        }
        char path[64];
        std::snprintf(path, sizeof(path), "/proc/self/fd/%d", writer);
        const auto wd = inotify_add_watch(m_fd, path, IN_MODIFY | IN_CLOSE_WRITE);
        if (wd < 0) {
            return false;
        }
        m_pending.try_emplace(wd, false);
        return true;
    }

    void clear()
    {
        for (const auto &[wd, ignored] : m_pending) {
            inotify_rm_watch(m_fd, wd);
        }
        m_pending.clear();
    }

    void drain(const std::function<void()> &completed)
    {
        alignas(inotify_event) char buffer[4096];
        for (ssize_t bytes; (bytes = read(m_fd, buffer, sizeof(buffer))) > 0;) {
            for (size_t offset = 0; offset < static_cast<size_t>(bytes);) {
                const auto *event = reinterpret_cast<const inotify_event *>(buffer + offset);
                offset += sizeof(inotify_event) + event->len;
                if (event->mask & IN_Q_OVERFLOW) {
                    clear();
                }
                const auto watched = m_pending.find(event->wd);
                if (watched == m_pending.end()) {
                    continue;
                }
                if (event->mask & IN_MODIFY) {
                    watched->second = true;
                }
                if (event->mask & (IN_CLOSE_WRITE | IN_IGNORED)) {
                    const bool sent = watched->second && (event->mask & IN_CLOSE_WRITE);
                    m_pending.erase(watched);
                    if (!(event->mask & IN_IGNORED)) {
                        inotify_rm_watch(m_fd, event->wd);
                    }
                    if (sent) {
                        completed();
                    }
                }
            }
        }
    }

private:
    int m_fd;
    std::unordered_map<int, bool> m_pending;
};
