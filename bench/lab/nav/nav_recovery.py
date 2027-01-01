"""Optional stationary bench session. Fall back to the map while SPI is late."""
import bench_movie
from bench import save
from mmi_j285_lab import mono_us


class Movie(bench_movie.Movie):
    def __init__(self, path, output):
        super().__init__(path, output)
        self.gaps = []
        self.pause = None

    def report(self):
        super().report()
        save(self.output / "movie-gaps.json",
             dict(version=1, instance=self.instance, origin="CLOCK_MONOTONIC", gaps=self.gaps))

    def halt(self, reason):
        # A late reply to a single in-flight zero-speed request is the only
        # recoverable condition. All other stops remain terminal.
        if (reason != "stale SPI acknowledgement" or self.stop is not None
                or not self.ack or self.issued != self.ack + 1):
            return super().halt(reason)
        if self.pause is None:
            self.pause = dict(reason=reason, stop_us=mono_us(), last_ack=self.ack,
                              last_ack_us=self.ack_us, pending=self.issued, resume_us=None)
            self.gaps.append(self.pause)
            self.report()

    def sample(self, ready):
        if self.start is not None and not ready:
            return super().halt("Navi no longer selected")
        previous, pending, requested = self.ack, self.issued, self.request_us
        picture = super().sample(ready)
        if picture is None or self.pause is None:
            return picture
        # The delayed reply itself never restarts video. Wait for a new
        # request and a timely matching SPI reply, both issued after the stop.
        if not (self.ack > self.pause["pending"] and self.ack == pending > previous
                and requested >= self.pause["stop_us"] and 0 <= self.ack_us - requested <= 1500000):
            return None
        self.pause.update(resume_us=picture[0]["video_host_us"], new_request_us=requested,
                          new_ack=self.ack, new_ack_us=self.ack_us)
        self.pause = None
        self.report()
        return picture
