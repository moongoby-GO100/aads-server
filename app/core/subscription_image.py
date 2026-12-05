"""Shared contract for the authenticated host image relay."""

SUBSCRIPTION_IMAGE_MODELS = {
    "codex-gpt-image-2": "codex",
    "agy-nano-banana-2": "antigravity",
}
SUBSCRIPTION_IMAGE_PATH = "/subscription-image"
IMAGE_PROMPT_MAX_BYTES = 12_000
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_EDGE = 4096
IMAGE_MAX_PIXELS = 12_000_000
IMAGE_CLI_TIMEOUT = 120
IMAGE_LEASE_WAIT = 20

IMAGE_RELAY_ERRORS = {
    "INVALID_INPUT": "텍스트 프롬프트로 이미지 한 장을 생성할 수 있습니다.",
    "NOT_CONFIGURED": "호스트 이미지 릴레이 또는 구독 CLI가 설정되지 않았습니다.",
    "RELAY_AUTH_FAILED": "호스트 이미지 릴레이 인증에 실패했습니다.",
    "RELAY_BUSY": "호스트 이미지 릴레이에 빈 실행 슬롯이 없습니다. 잠시 후 다시 시도하세요.",
    "SUBSCRIPTION_AUTH_REQUIRED": "호스트 CLI에서 구독 계정 로그인을 확인하세요.",
    "SUBSCRIPTION_LIMIT": "구독 계정의 이미지 생성 한도에 도달했습니다.",
    "SUBSCRIPTION_TIMEOUT": "구독 이미지 생성 응답 시간이 초과되었습니다.",
    "SUBSCRIPTION_ARTIFACT_INVALID": "요청에 대응하는 유효한 이미지 파일을 확인할 수 없습니다.",
    "PROVIDER_UNAVAILABLE": "구독 CLI에서 이미지 생성을 완료하지 못했습니다.",
}


class SubscriptionImageError(ValueError):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or IMAGE_RELAY_ERRORS[code])
