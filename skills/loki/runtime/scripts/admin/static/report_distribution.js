    // Shared detail controls bind these handlers before the local report loads.
    // Unsupported actions must reject even when recovery re-enables a control.
    async function unavailableDistribution() {
      throw new Error('이 로컬 모듈에서는 외부 게시나 댓글 내보내기를 지원하지 않습니다.');
    }

    const postToNaverCafe = unavailableDistribution;
    const fillNaverCafeDraft = unavailableDistribution;
    const copyNaverCafeDraft = unavailableDistribution;
    const previewNaverCafeDraft = unavailableDistribution;
    const openChzzkCommentWriter = unavailableDistribution;
    const copyChzzkCommentDraft = unavailableDistribution;
    const previewChzzkCommentDraft = unavailableDistribution;
    const previewYoutube = unavailableDistribution;
    const saveYoutubeAlignment = unavailableDistribution;

    function setNaverCafeStatus(message, kind) {
      setStatus(message, kind);
    }

    function setChzzkCommentStatus(message, kind) {
      setStatus(message, kind);
    }

    function resetNaverCafeDraft() {
      naverCafeDraft = null;
    }

    function resetChzzkCommentDraft() {
      chzzkCommentDraft = null;
    }

    function renderChzzkCommentDraft() {
      resetChzzkCommentDraft();
    }

    async function copyYoutubeText() {
      const text = typeof youtubeState?.text === 'string' ? youtubeState.text.trim() : '';
      if (!text) throw new Error('저장된 YouTube 목차가 없습니다.');
      try {
        await navigator.clipboard.writeText(text);
      } catch {
        throw new Error('브라우저가 복사를 막았습니다. 미리보기 영역을 직접 복사해 주세요.');
      }
      setStatus('YouTube 목차를 복사했습니다.', 'ok');
    }
