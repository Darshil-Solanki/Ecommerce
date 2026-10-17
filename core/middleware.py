import uuid

from ecommerce.log_config import request_id_var


class RequestIDMiddleware:
    """Tags every log record written while handling a request with a request id."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = request_id_var.set(uuid.uuid4().hex[:12])
        try:
            return self.get_response(request)
        finally:
            request_id_var.reset(token)
