// SPDX-License-Identifier: GPL-2.0-or-later
#include "x11_requests.h"

#include <QCoreApplication>
#include <QDateTime>
#include <cstdio>

int main(int argc, char **argv)
{
    QCoreApplication app(argc, argv);
    X11Requests requests([](uint32_t client, uint32_t requestor, uint32_t pid, uint32_t serverTime) {
        printf("%lld %u %u %u %u\n",
            static_cast<long long>(QDateTime::currentMSecsSinceEpoch()), client, requestor, pid, serverTime);
        fflush(stdout);
    });
    if (!requests.start()) {
        return 1;
    }
    puts("ready");
    fflush(stdout);
    return app.exec();
}
