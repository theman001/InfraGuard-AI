// 서버가 그린 화면에 더하는 최소 동작. 없어도 모든 제출은 된다.

// 되돌리기 어려운 동작은 한 번 더 묻는다
document.addEventListener("submit", (event) => {
  const text = event.submitter?.dataset.confirm;
  if (text && !confirm(text)) event.preventDefault();
});

// 긴 입력칸에서는 Ctrl+Enter(⌘+Enter)로 제출한다. 버튼을 누르는 것과 같아 비활성이면 아무 일도 없다
document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && event.target.tagName === "TEXTAREA") {
    event.target.form?.querySelector("button.primary")?.click();
  }
});

// 작성 중인 입력을 탭 안에 보관한다 (다른 메뉴에 다녀와도 남게)
if (document.body.hasAttribute("data-clear-drafts")) sessionStorage.clear();
for (const field of document.querySelectorAll("[data-draft]")) {
  const key = `draft:${document.body.dataset.user}:${field.name}`;
  const saved = sessionStorage.getItem(key);
  if (saved !== null && !field.hasAttribute("data-filled")) field.value = saved;
  if (field.tagName === "SELECT" && field.selectedIndex < 0) field.selectedIndex = 0; // 삭제된 템플릿
  field.addEventListener("input", () => sessionStorage.setItem(key, field.value));
}

// 회사 컨텍스트 선택에 맞춰 항목 표시를 바꾼다
const picker = document.querySelector("select[data-template-picker]");
if (picker) {
  const show = () => {
    for (const block of document.querySelectorAll("[data-template]")) {
      block.hidden = block.dataset.template !== picker.value;
    }
  };
  picker.addEventListener("change", show);
  show();
}

// 표 걸러 보기
for (const box of document.querySelectorAll("input[data-filter]")) {
  box.addEventListener("input", () => {
    const word = box.value.trim().toLowerCase();
    for (const row of document.querySelectorAll(`${box.dataset.filter} tbody tr`)) {
      row.hidden = !row.textContent.toLowerCase().includes(word);
    }
  });
}

// 진행 중인 작업: 2초마다 상태를 묻고, 끝나면 화면을 다시 읽는다
const live = document.querySelector("[data-poll]");
if (live) {
  const tick = async () => {
    try {
      const response = await fetch(live.dataset.poll);
      const status = await response.json();
      if (!status.running) return location.reload();
      live.textContent = status.text;
    } catch (error) {
      if (error instanceof SyntaxError) return location.reload(); // 로그인 화면으로 밀려난 경우
    }
    setTimeout(tick, 2000);
  };
  setTimeout(tick, 2000);
}
