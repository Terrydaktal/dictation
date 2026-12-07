// SPDX-License-Identifier: GPL-2.0-or-later
#include "pipe_completion.h"

#include <cstdlib>

int main()
{
    PipeCompletion completion;
    int transfer[2];
    if (pipe(transfer) != 0 || !completion.watch(transfer[1])) {
        return EXIT_FAILURE;
    }
    int receipts = 0;
    const auto ack = [&] { ++receipts; };
    const int writer = dup(transfer[1]);
    if (writer < 0 || write(writer, "text", 4) != 4) {
        return EXIT_FAILURE;
    }
    close(transfer[1]); // The bytes were written, but there is still a writer.
    completion.drain(ack);
    if (receipts != 0) {
        return EXIT_FAILURE;
    }
    close(writer);
    completion.drain(ack);
    char data[4];
    if (receipts != 1 || read(transfer[0], data, sizeof(data)) != 4) {
        return EXIT_FAILURE;
    }
    close(transfer[0]);
    if (pipe(transfer) != 0 || !completion.watch(transfer[1])) {
        return EXIT_FAILURE;
    }
    close(transfer[1]); // An empty/failed transfer must not trigger restoration.
    completion.drain(ack);
    close(transfer[0]);
    return receipts == 1 ? EXIT_SUCCESS : EXIT_FAILURE;
}
