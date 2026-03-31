import logging
from flask import Flask
from views import blueprint

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def create_app():
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    return app


app = create_app()

if __name__ == "__main__":
    # threaded=True 使开发模式下每个请求有独立线程，
    # 避免同步接口阻塞时异步接口的进度回调被卡住。
    app.run(host="0.0.0.0", port=3401, debug=True, threaded=True)
