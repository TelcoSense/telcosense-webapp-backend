from waitress import serve

from wsgi import app

if __name__ == "__main__":
    serve(
        app,
        host="127.0.0.1",
        port=5001,
        threads=8,
        max_request_body_size=app.config["MAX_CONTENT_LENGTH"],
    )
