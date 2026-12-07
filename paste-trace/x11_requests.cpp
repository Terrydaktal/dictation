// SPDX-License-Identifier: GPL-2.0-or-later
#include "x11_requests.h"

#include <QSocketNotifier>
#include <algorithm>
#include <array>
#include <cstdlib>
#include <cstring>
#include <utility>
#include <X11/Xlib.h>
#include <X11/Xproto.h>
#include <X11/extensions/record.h>
#include <xcb/res.h>

struct X11Requests::State
{
    Display *control = nullptr;
    Display *events = nullptr;
    xcb_connection_t *resolver = nullptr;
    XRecordContext context = 0;
    Atom clipboard = None;
    std::array<Atom, 6> textTypes{};
    Callback callback;
    std::unique_ptr<QSocketNotifier> notifier;

    ~State()
    {
        notifier.reset();
        if (context) {
            XRecordDisableContext(control, context);
            XRecordFreeContext(control, context);
        }
        if (events) {
            XCloseDisplay(events);
        }
        if (control) {
            XCloseDisplay(control);
        }
        if (resolver) {
            xcb_disconnect(resolver);
        }
    }

    static void intercepted(XPointer closure, XRecordInterceptData *data)
    {
        auto &state = *reinterpret_cast<State *>(closure);
        if (data->category == XRecordFromClient && data->data_len == sz_xConvertSelectionReq / 4) {
            xConvertSelectionReq request;
            std::memcpy(&request, data->data, sizeof(request));
            const auto decode = [data](uint32_t value) {
                return data->client_swapped ? __builtin_bswap32(value) : value;
            };
            const auto target = decode(request.target);
            if (request.reqType == X_ConvertSelection && decode(request.selection) == state.clipboard
                && target != None && std::ranges::find(state.textTypes, target) != state.textTypes.end()) {
                state.callback(data->id_base, decode(request.requestor),
                    state.clientPid(data->id_base), data->server_time);
            }
        }
        XRecordFreeData(data);
    }

    uint32_t clientPid(uint32_t client) const
    {
        if (!resolver || xcb_connection_has_error(resolver)) {
            return 0;
        }
        const xcb_res_client_id_spec_t spec{client, XCB_RES_CLIENT_ID_MASK_LOCAL_CLIENT_PID};
        const auto cookie = xcb_res_query_client_ids(resolver, 1, &spec);
        const std::unique_ptr<xcb_res_query_client_ids_reply_t, decltype(&std::free)> reply(
            xcb_res_query_client_ids_reply(resolver, cookie, nullptr), std::free);
        if (reply) {
            for (auto ids = xcb_res_query_client_ids_ids_iterator(reply.get()); ids.rem;
                 xcb_res_client_id_value_next(&ids)) {
                if ((ids.data->spec.mask & XCB_RES_CLIENT_ID_MASK_LOCAL_CLIENT_PID)
                    && xcb_res_client_id_value_value_length(ids.data) > 0) {
                    return *xcb_res_client_id_value_value(ids.data);
                }
            }
        }
        return 0;
    }
};

X11Requests::X11Requests(Callback callback)
    : m_callback(std::move(callback))
{
}

X11Requests::~X11Requests() = default;

bool X11Requests::start()
{
    if (m_state) {
        return true;
    }
    auto state = std::make_unique<State>();
    state->control = XOpenDisplay(nullptr);
    int major = 0, minor = 0;
    if (!state->control || !XRecordQueryVersion(state->control, &major, &minor)) {
        return false;
    }
    state->events = XOpenDisplay(nullptr);
    if (!state->events) {
        return false;
    }
    state->resolver = xcb_connect(nullptr, nullptr);
    state->clipboard = XInternAtom(state->control, "CLIPBOARD", False);
    const char *names[] = {"UTF8_STRING", "STRING", "TEXT", "COMPOUND_TEXT", "text/plain", "text/plain;charset=utf-8"};
    for (size_t i = 0; i < state->textTypes.size(); ++i) {
        state->textTypes[i] = XInternAtom(state->control, names[i], False);
    }
    XRecordRange *range = XRecordAllocRange();
    if (!range) {
        return false;
    }
    range->core_requests.first = range->core_requests.last = X_ConvertSelection;
    XRecordClientSpec clients = XRecordAllClients;
    state->context = XRecordCreateContext(state->control, 0, &clients, 1, &range, 1);
    XFree(range);
    XSync(state->control, False);
    state->callback = m_callback;
    auto *reader = state.get();
    if (!state->context || !XRecordEnableContextAsync(state->events, state->context,
            State::intercepted, reinterpret_cast<XPointer>(reader))) {
        return false;
    }
    state->notifier = std::make_unique<QSocketNotifier>(ConnectionNumber(state->events), QSocketNotifier::Read);
    QObject::connect(state->notifier.get(), &QSocketNotifier::activated, [reader]() {
        XRecordProcessReplies(reader->events);
    });
    m_state = std::move(state);
    return true;
}

void X11Requests::stop()
{
    m_state.reset();
}
