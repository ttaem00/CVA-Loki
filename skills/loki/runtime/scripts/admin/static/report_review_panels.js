    // The shared detail page binds these actions before it loads a report.
    async function unavailableReviewAction() {
      throw new Error('이 로컬 모듈에서는 번들 편집과 운영자 메모 검토를 지원하지 않습니다.');
    }

    const previewBundleMembership = unavailableReviewAction;
    const saveBundleMembership = unavailableReviewAction;
    const previewManagerNoteActions = unavailableReviewAction;

    function resetBundleMembership() {
      setStatus('이 로컬 모듈에서는 번들 편집을 지원하지 않습니다.', 'warn');
    }

    function renderAdminOnlyPanel() {
      // The local outline editor docks beside the server review tools.
      const tools = document.querySelector('#adminPanel > .cockpit-flow');
      if (!tools) return;
      tools.style.display = 'none';
      for (const control of tools.querySelectorAll('button, input, textarea, select')) {
        control.disabled = true;
      }
    }

    function applyYoutubePayload(data) {
      youtubeState = data || {};
      youtubePreviewEl.textContent = youtubeState.text || '결과 없음';
      youtubeMetaEl.textContent = youtubeState.youtube_title || '';
      updateCopyBtnState();
    }
