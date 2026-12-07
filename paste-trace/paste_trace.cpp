// SPDX-License-Identifier: GPL-2.0-or-later
#include "pipe_completion.h"

#include <effect/effect.h>
#include <input.h>
#include <main.h>
#include <wayland/display.h>
#include <wayland/seat.h>
#include <wayland_server.h>
#include <window.h>
#include <workspace.h>
#if KWIN_BUILD_X11
#include <x11window.h>
#endif

#include <QDateTime>
#include <QDir>
#include <QFile>
#include <QProcess>
#include <QStandardPaths>
#include <QSocketNotifier>
#include <QTimer>
#include <cstring>
#include <memory>
#include <unordered_map>
#include <linux/input-event-codes.h>
#include <wayland-server-core.h>

namespace KWin {
namespace {
constexpr auto prefix = "application/x-assistant-dictation-trace-";

QString pasteId(const char *mime)
{
    if (mime && strncmp(mime, prefix, strlen(prefix)) == 0) {
        const auto id = QString::fromLatin1(mime + strlen(prefix));
        const auto uuid = QUuid::fromString(id);
        if (!uuid.isNull() && uuid.toString(QUuid::WithoutBraces) == id) {
            return id;
        }
    }
    return {};
}

bool textMime(const char *type)
{
    return type && (!strcmp(type, "text/plain") || !strcmp(type, "text/plain;charset=utf-8")
        || !strcmp(type, "UTF8_STRING") || !strcmp(type, "STRING") || !strcmp(type, "TEXT"));
}

QString logToken(QString value)
{
    for (auto &character : value) {
        if (!(character.isLetterOrNumber() || character == u'-' || character == u'_' || character == u'.')) {
            character = u'_';
        }
    }
    return value.isEmpty() ? QStringLiteral("unknown") : value.left(96);
}

QString processName(pid_t pid)
{
    QFile file(QStringLiteral("/proc/%1/comm").arg(pid));
    return file.open(QIODevice::ReadOnly) ? logToken(QString::fromUtf8(file.read(128)).trimmed())
                                        : QStringLiteral("unknown");
}

QString runtimeDirectory()
{
    return QStandardPaths::writableLocation(QStandardPaths::RuntimeLocation)
        + QStringLiteral("/assistant-desktop-dictation");
}

QString receiptDirectory(const QString &id)
{
    return runtimeDirectory() + QStringLiteral("/paste-receipts/") + id;
}
}

class PasteTrace : public Effect
{
    Q_OBJECT
public:
    PasteTrace()
        : m_seat(waylandServer() ? waylandServer()->seat() : nullptr)
    {
        if (!m_seat) {
            return;
        }
        if (m_transfers.fd() >= 0) {
            auto *notifier = new QSocketNotifier(m_transfers.fd(), QSocketNotifier::Read, this);
            connect(notifier, &QSocketNotifier::activated, this, [this] {
                m_transfers.drain([this] {
                    if (!m_taggedId.isEmpty() && m_taggedId == m_id) {
                        QFile receipt(receiptDirectory(m_id) + QStringLiteral("/delivered"));
                        if (receipt.open(QIODevice::WriteOnly | QIODevice::NewOnly)) {
                            write("clipboard_transfer_closed");
                        }
                    }
                });
            });
        }
        m_timer.setSingleShot(true);
        connect(&m_timer, &QTimer::timeout, this, [this] {
            write("trace_closed");
            m_id.clear();
            m_taggedSource = nullptr;
            m_taggedId.clear();
            m_shortcutClient = nullptr;
            m_transfers.clear();
            m_offers.clear();
        });
        // The installed KWin SDK only forward-declares AbstractDataSource.
        connect(m_seat, SIGNAL(selectionChanged(KWin::AbstractDataSource*)), this, SLOT(selectionChanged()));
        connect(workspace(), &Workspace::windowActivated, this, [this](Window *window) {
            m_shortcutClient = nullptr;
            if (!m_id.isEmpty()) {
                write("focus_changed", QStringLiteral("app=%1 pid=%2")
                    .arg(window ? logToken(window->resourceClass()) : QStringLiteral("none"))
                    .arg(window ? window->pid() : 0));
            }
        });
        m_logger = wl_display_add_protocol_logger(*waylandServer()->display(), protocolEvent, this);
        if (m_logger && m_transfers.fd() >= 0 && QDir().mkpath(runtimeDirectory())) {
            QFile available(runtimeDirectory() + QStringLiteral("/paste-receipts.available"));
            m_madeCapabilityMarker = available.open(QIODevice::WriteOnly);
        }
#if KWIN_BUILD_X11
        connect(kwinApp(), &Application::x11ConnectionChanged, this, &PasteTrace::startX11, Qt::QueuedConnection);
        connect(&m_x11, &QProcess::readyReadStandardOutput, this, &PasteTrace::readX11);
        connect(&m_x11, &QProcess::errorOccurred, this, [](QProcess::ProcessError) {
            qInfo("dictation-paste-trace xwayland_probe=unavailable");
        });
        startX11();
#endif
        qInfo("dictation-paste-trace native_wayland=ready transfer_receipts=%s",
            m_transfers.fd() >= 0 ? "ready" : "unavailable");
    }

    ~PasteTrace() override
    {
        if (m_madeCapabilityMarker) {
            QFile::remove(runtimeDirectory() + QStringLiteral("/paste-receipts.available"));
        }
        if (m_logger) {
            wl_protocol_logger_destroy(m_logger);
        }
        m_offers.clear();
#if KWIN_BUILD_X11
        if (m_x11.state() != QProcess::NotRunning) {
            m_x11.kill();
            m_x11.waitForFinished(100);
        }
#endif
    }

private:
    struct Offer {
        wl_listener destroyed;
        PasteTrace *trace;
        wl_resource *resource;
        QString id;
        bool dictated;
        bool clipboard;

        ~Offer()
        {
            wl_list_remove(&destroyed.link);
        }
    };

    void write(const char *event, const QString &details = {}) const
    {
        if (!m_verboseTrace) {
            return;
        }
        qInfo("dictation-paste-trace paste_id=%s unix_ms=%lld event=%s %s",
            qPrintable(m_id), static_cast<long long>(QDateTime::currentMSecsSinceEpoch()), event,
            qPrintable(details));
    }

private Q_SLOTS:
    void selectionChanged()
    {
        auto *source = m_seat->selection();
        const auto id = source && source == m_taggedSource ? m_taggedId : QString();
        if (!id.isEmpty()) {
            if (id != m_id) {
                // The first selection event may have been sent before selectionChanged().
                std::erase_if(m_offers, [&id](const auto &entry) { return entry.second->id != id; });
                m_shortcutClient = nullptr;
                m_transfers.clear();
                m_verboseTrace = QFile::exists(runtimeDirectory() + QStringLiteral("/paste-trace.enabled"));
            }
            m_id = id;
            m_start = QDateTime::currentMSecsSinceEpoch();
            m_timer.start(5000);
            write("clipboard_selected", QStringLiteral("offer=dictation"));
        } else if (!m_id.isEmpty()) {
            m_taggedSource = nullptr;
            m_taggedId.clear();
            m_shortcutClient = nullptr;
            m_transfers.clear();
            write("clipboard_selected", source ? QStringLiteral("offer=replacement") : QStringLiteral("offer=none"));
        }
    }

private:
    static bool isOffer(const char *iface)
    {
        return !strcmp(iface, "wl_data_offer") || !strcmp(iface, "ext_data_control_offer_v1")
            || !strcmp(iface, "zwlr_data_control_offer_v1");
    }

    static void protocolEvent(void *context, wl_protocol_logger_type direction, const wl_protocol_logger_message *msg)
    {
        if (msg->arguments_count < 1) {
            return;
        }
        auto *trace = static_cast<PasteTrace *>(context);
        const char *iface = wl_resource_get_class(msg->resource);
        const char *name = msg->message->name;
        if (direction == WL_PROTOCOL_LOGGER_EVENT && !strcmp(name, "selection")
            && (!strcmp(iface, "wl_data_device") || !strcmp(iface, "ext_data_control_device_v1")
                || !strcmp(iface, "zwlr_data_control_device_v1"))) {
            trace->recordOffer(reinterpret_cast<wl_resource *>(msg->arguments[0].o));
        } else if (direction == WL_PROTOCOL_LOGGER_EVENT && !strcmp(name, "offer") && isOffer(iface)) {
            const auto id = pasteId(msg->arguments[0].s);
            if (!id.isEmpty()) {
                trace->trackOffer(msg->resource, id, true);
            }
        } else if (direction == WL_PROTOCOL_LOGGER_EVENT && !strcmp(iface, "wl_keyboard") && !strcmp(name, "key")
            && msg->arguments_count >= 4 && msg->arguments[2].u == KEY_V && msg->arguments[3].u == 1
            && !trace->m_taggedId.isEmpty() && input()->keyboardModifiers().testFlag(Qt::ControlModifier)
            && QFile::exists(receiptDirectory(trace->m_taggedId) + QStringLiteral("/armed"))) {
            // Gate receipts on Ctrl+V actually being dispatched, not speculative clipboard reads.
            trace->m_shortcutClient = wl_resource_get_client(msg->resource);
        } else if (direction == WL_PROTOCOL_LOGGER_REQUEST && !strcmp(name, "receive")) {
            const bool app = !strcmp(iface, "wl_data_offer");
            if (msg->arguments_count >= 2 && isOffer(iface) && textMime(msg->arguments[0].s)) {
                trace->recordReceive(msg->resource, app, msg->arguments[1].h);
            }
        }
    }

    void recordOffer(wl_resource *resource)
    {
        if (!resource) {
            return;
        }
        if (const auto offer = m_offers.find(resource); offer != m_offers.end()) {
            if (offer->second->dictated) {
                m_taggedSource = m_seat->selection();
                m_taggedId = offer->second->id;
            }
            offer->second->clipboard = true;
        } else if (!m_id.isEmpty()) {
            trackOffer(resource, m_id, false);
        }
    }

    void trackOffer(wl_resource *resource, const QString &id, bool dictated)
    {
        if (m_offers.size() >= 512) {
            return;
        }
        auto offer = std::unique_ptr<Offer>(new Offer{{}, this, resource, id, dictated, !dictated});
        offer->destroyed.notify = [](wl_listener *listener, void *) {
            Offer *entry = wl_container_of(listener, entry, destroyed);
            entry->trace->m_offers.erase(entry->resource);
        };
        wl_resource_add_destroy_listener(resource, &offer->destroyed);
        m_offers.insert_or_assign(resource, std::move(offer));
    }

    void recordReceive(wl_resource *resource, bool app, int fd)
    {
        const auto offer = m_offers.find(resource);
        if (offer == m_offers.end() || !offer->second->clipboard
            || m_id.isEmpty() || offer->second->id != m_id) {
            return;
        }
        pid_t pid = 0;
        wl_client_get_credentials(wl_resource_get_client(resource), &pid, nullptr, nullptr);
        const auto *focus = workspace()->activeWindow();
        const bool focused = focus && focus->pid() == pid;
        if (app && focused && offer->second->dictated && m_taggedId == m_id
            && m_shortcutClient == wl_resource_get_client(resource)) {
            m_transfers.watch(fd);
        }
        if (!m_verboseTrace) {
            return;
        }
        write("clipboard_request",
            QStringLiteral("transport=%1 offer=%2 pid=%3 process=%4 focused_client=%5 app=%6")
                .arg(app ? QStringLiteral("wayland") : QStringLiteral("wayland-data-control"))
                .arg(offer->second->dictated ? QStringLiteral("dictation") : QStringLiteral("replacement"))
                .arg(pid).arg(processName(pid)).arg(focused ? 1 : 0)
                .arg(focused ? logToken(focus->resourceClass()) : QStringLiteral("unknown")));
    }

#if KWIN_BUILD_X11
    void startX11()
    {
        if (!kwinApp()->x11Connection() || m_x11.state() != QProcess::NotRunning) {
            return;
        }
        const auto override = qEnvironmentVariable("DICTATION_PASTE_TRACE_X11_PROBE");
        m_x11.start(override.isEmpty() ? QStringLiteral(TRACE_LIBEXEC "/dictation-paste-trace-x11") : override, QStringList{});
    }

    void readX11()
    {
        while (m_x11.canReadLine()) {
            const auto raw = m_x11.readLine().trimmed();
            if (raw == "ready") {
                qInfo("dictation-paste-trace xwayland_probe=ready");
                continue;
            }
            const auto values = raw.split(' ');
            if (!m_verboseTrace || m_id.isEmpty() || values.size() != 5 || values[0].toLongLong() < m_start) {
                continue;
            }
            const auto *focus = qobject_cast<X11Window *>(workspace()->activeWindow());
            auto *conn = kwinApp()->x11Connection();
            const auto client = values[1].toUInt();
            const auto pid = values[3].toUInt();
            const bool focused = client && focus && conn
                && ((focus->window() & ~xcb_get_setup(conn)->resource_id_mask) == client);
            const auto selection = m_seat->selection();
            write("clipboard_request",
                QStringLiteral("transport=xwayland observed_unix_ms=%1 client_xid=%2 requestor_xid=%3 "
                               "pid=%4 process=%5 server_time_ms=%6 focused_client=%7 app=%8 seat_offer_at_observation=%9")
                    .arg(values[0].toLongLong()).arg(client).arg(values[2].toUInt())
                    .arg(pid).arg(processName(pid)).arg(values[4].toUInt()).arg(focused ? 1 : 0)
                    .arg(focused ? logToken(focus->resourceClass()) : QStringLiteral("unknown"))
                    .arg(!selection ? QStringLiteral("none") : (selection == m_taggedSource
                        ? QStringLiteral("dictation") : QStringLiteral("replacement"))));
        }
    }
#endif

    SeatInterface *m_seat;
    wl_protocol_logger *m_logger = nullptr;
    QTimer m_timer;
    QString m_id;
    QString m_taggedId;
    AbstractDataSource *m_taggedSource = nullptr;
    wl_client *m_shortcutClient = nullptr;
    PipeCompletion m_transfers;
    bool m_verboseTrace = false;
    bool m_madeCapabilityMarker = false;
    qint64 m_start = 0;
    std::unordered_map<wl_resource *, std::unique_ptr<Offer>> m_offers;
#if KWIN_BUILD_X11
    QProcess m_x11;
#endif
};

KWIN_EFFECT_FACTORY_ENABLED(PasteTrace, "metadata.json", return false;)
}

#include "paste_trace.moc"
