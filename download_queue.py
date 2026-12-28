"""A first-come, first-served limit on simultaneous downloads."""

import asyncio


class Ticket:
    def __init__(self, user_id: int) -> None:
        self.user_id = user_id
        self.turn: asyncio.Future = asyncio.get_running_loop().create_future()
        self.position_shown = 0


class DownloadQueue:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.running: set[Ticket] = set()
        self.waiting: list[Ticket] = []

    def join(self, user_id: int) -> Ticket:
        ticket = Ticket(user_id)
        self.waiting.append(ticket)
        self._advance()
        return ticket

    def position(self, ticket: Ticket) -> int:
        """1 for the next in line, 0 once it has started or left."""
        return self.waiting.index(ticket) + 1 if ticket in self.waiting else 0

    def count(self, user_id: int) -> int:
        return sum(t.user_id == user_id for t in (*self.running, *self.waiting))

    def cancel(self, ticket: Ticket) -> bool:
        """Only a request that has not started can be cancelled."""
        if ticket not in self.waiting:
            return False
        self.waiting.remove(ticket)
        ticket.turn.cancel()
        return True

    def leave(self, ticket: Ticket) -> None:
        self.cancel(ticket)
        self.running.discard(ticket)
        self._advance()

    def _advance(self) -> None:
        while self.waiting and len(self.running) < self.limit:
            ticket = self.waiting.pop(0)
            self.running.add(ticket)
            ticket.turn.set_result(None)
