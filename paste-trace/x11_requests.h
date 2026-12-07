// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <cstdint>
#include <functional>
#include <memory>

class X11Requests
{
public:
    using Callback = std::function<void(uint32_t client, uint32_t requestor, uint32_t pid, uint32_t serverTime)>;
    explicit X11Requests(Callback callback);
    ~X11Requests();
    bool start();
    void stop();

private:
    struct State;
    Callback m_callback;
    std::unique_ptr<State> m_state;
};
