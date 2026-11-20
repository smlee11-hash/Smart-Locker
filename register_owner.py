"""이전 단일 ID 덮어쓰기 도구 대신 실제 웹 키오스크 등록 화면을 안내합니다."""
def main():
    print("지문 등록은 고유 ID 저장을 지원하는 웹 키오스크 화면으로 통합되었습니다.")
    print("관리자 기능 설정: python app.py --set-admin-password")
    print("실행: python app.py")
    print("접속: http://127.0.0.1:5000 → 지문 등록 → 이름 또는 아이디 입력")
    print("기존 센서 지문은 그대로 사용하며, ID 1을 덮어쓰지 않습니다.")


if __name__ == "__main__":
    main()
