import unittest

from pi_dictate_service.protocol import MAX_FRAME_BYTES, FrameDecoder, ProtocolError, parse_request


class FrameDecoderRegressionTests(unittest.TestCase):
    def test_accepts_pipelined_bounded_frames_larger_than_aggregate_limit(self) -> None:
        decoder = FrameDecoder()
        frame = b'{"version":2,"type":"ping","requestId":"request"}\n'
        payload = frame * ((MAX_FRAME_BYTES // len(frame)) + 1)

        self.assertGreater(len(payload), MAX_FRAME_BYTES + 1)
        decoded = decoder.feed(payload)

        self.assertEqual(len(decoded), payload.count(b"\n"))
        self.assertEqual(decoded[0]["requestId"], "request")


class InputRequestSchemaTests(unittest.TestCase):
    def test_new_request_types_reject_missing_or_additional_fields(self) -> None:
        base = {"version": 2, "requestId": "request"}
        generation = {"generationId": "generation"}
        cases = (
            {**base, "type": "hello_input", **generation},
            {**base, "type": "start_input"},
            {**base, "type": "start_input", **generation, "sampleRate": 16_000},
            {**base, "type": "audio", **generation},
            {**base, "type": "audio", **generation, "pcm": None},
            {**base, "type": "audio", **generation, "pcm": "AAA=", "sampleRate": 16_000},
            {**base, "type": "start", **generation, "pcm": "AAA="},
        )
        for frame in cases:
            with self.subTest(frame=frame), self.assertRaises(ProtocolError) as error:
                parse_request(frame)
            self.assertEqual(error.exception.code, "invalid_request")


if __name__ == "__main__":
    unittest.main()
