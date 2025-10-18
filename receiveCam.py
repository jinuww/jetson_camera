import cv2
import zmq
import numpy as np

def main():
    context = zmq.Context()
    socket = context.socket(zmq.SUB)
    socket.connect("tcp://127.0.0.1:5005")
    socket.setsockopt(zmq.SUBSCRIBE, b'')

    while True:
        jpeg_bytes = socket.recv()
        np_data = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        frame = cv2.imdecode(np_data, cv2.IMREAD_COLOR)
        if frame is None:
            continue
        cv2.imshow('Display', frame)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    cv2.destroyAllWindows()
    socket.close()
    context.term()

if __name__ == '__main__':
    main()
