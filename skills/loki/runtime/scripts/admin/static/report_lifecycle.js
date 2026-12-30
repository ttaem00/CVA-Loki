    let savedMd = '';
    let editorialReviewReadError = null;
    // Preserve the complete Markdown separately from the outline editor.
    let normalReportMarkdown = '';
    function workspaceRevisionHistoryUrl() {
      const query = new URLSearchParams(location.search);
      query.set('history', '1');
      return '/report-workspace?' + query;
    }

    function encodeFrameParam(value) {
      return encodeURIComponent(value).replace(/'/g, '%27');
    }

    async function loadPreviewFrameHtml(url) {
      try {
        const response = await fetch(url, { cache: 'no-store' });
        if (!response.ok) throw new Error(`preview html ${response.status}`);
        previewFrame.removeAttribute('src');
        previewFrame.srcdoc = await response.text();
      } catch (_err) {
        previewFrame.removeAttribute('srcdoc');
        previewFrame.src = url;
      }
    }

    async function loadReport() {
      if (!base) throw new Error('base 파라미터가 없습니다.');
      if (new URLSearchParams(location.search).get('history') === '1') {
        location.replace(workspaceRevisionHistoryUrl());
        return false;
      }
      const previewReady = loadPreviewFrameHtml(`/api/saved-html?base=${encodeFrameParam(base)}&format=latest&t=${Date.now()}`);
      const slowTimer = setTimeout(() => {
        setStatus('서버 응답 대기 중… (리포트 수가 많으면 첫 로드는 느릴 수 있어요)', 'info');
      }, 5000);
      let data;
      try {
        data = await api(`/api/report?base=${encodeURIComponent(base)}&view=editor`);
      } finally {
        clearTimeout(slowTimer);
      }
      editorialReviewReadError = data.editorial_review_error || null;
      titleTextEl.textContent = data.title;
      document.title = `${data.title} — Report Admin`;

      const isBundle = data.kind === 'bundle';
      const isChzzk = !data.source_platform || data.source_platform === 'chzzk';
      // #448 source manifest 는 번들엔 적용 X — 링크 숨김.
      if (sourceManifestLinkEl) {
        sourceManifestLinkEl.style.display = isBundle ? 'none' : '';
      }
      if (workEvidenceLinkEl) {
        workEvidenceLinkEl.style.display = isBundle ? 'none' : '';
      }
      if (isBundle) {
        const vodList = (data.video_nos || []).map(v =>
          `<a href="/edit?base=${encodeURIComponent(v)}" target="_blank">${v}</a>`
        ).join(', ');
        metaEl.innerHTML = `📦 번들 · VOD ${data.vod_count || 0}개: ${vodList}${data.site_only ? ' · 공개만' : ''}`;
        document.querySelector('.youtube-section').style.display = 'none';
        if (naverCafePanelEl) naverCafePanelEl.style.display = '';
        if (chzzkCommentGroupEl) chzzkCommentGroupEl.style.display = '';
        renderAdminOnlyPanel(data);
        // 번들엔 단일 플레이어가 없음 — split view 비활성(VOD별 페이지에서 사용).
        splitVideoNo = '';
        if (splitViewToggleBtn) {
          splitViewToggleBtn.disabled = true;
          splitViewToggleBtn.title = '번들 보고서에는 플레이어가 없습니다. VOD별 편집 페이지에서 쓸 수 있어요.';
        }
        setSplitView(false, { silent: true });
      } else {
        const summaryPipelineLabel = data.summary_pipeline && data.summary_pipeline.label
          ? data.summary_pipeline.label
          : '방식 기록 없음 (과거 결과)';
        const isComposedReview = data.qg1_review_packet
          && data.qg1_review_packet.projection_mode === 'composed_review_draft';
        const summarySourceLabel = isComposedReview
          ? '편집 출처 ChatGPT 초안 + 기존 분석 보강'
          : `요약 방식 ${summaryPipelineLabel}`;
        metaEl.textContent = `영상번호 ${data.video_no} · ${data.channel} · ${summarySourceLabel}${data.site_only ? ' · 공개만 (자막 없음)' : ''}`;
        if (canonicalConflictBannerEl) {
          canonicalConflictBannerEl.hidden = !data.canonical_conflict;
          const conflictSource = data.canonical_source === 'site'
            ? '현재 공개 정본을 보여줍니다. 로컬 편집 파일 연결이 명확하지 않습니다.'
            : '현재 가장 최근 로컬 보고서를 보여줍니다. 어떤 파일이 정본인지 확인이 필요합니다.';
          canonicalConflictBannerEl.textContent = data.canonical_conflict
            ? `중복 보고서 ${Number(data.duplicate_artifact_count || 0)}개: ${conflictSource} 저장 전에 본문을 확인하세요.`
            : '';
        }
        const youtubeSection = document.querySelector('.youtube-section');
        const hasLocalText = typeof data.youtube_alignment?.text === 'string' && data.youtube_alignment.text.trim().length > 0;
        youtubeSection.style.display = hasLocalText ? '' : 'none';
        if (hasLocalText) {
          // Existing text is copyable. The local store has no alignment service.
          for (const item of youtubeSection.querySelectorAll('.steps, .field, .summary-hint, #anchorGrid, #youtubePreviewBtn, #youtubeSaveBtn')) {
            item.hidden = true;
          }
        }
        if (naverCafePanelEl) naverCafePanelEl.style.display = '';
        if (chzzkCommentGroupEl) chzzkCommentGroupEl.style.display = isChzzk ? '' : 'none';
        applyYoutubePayload(data.youtube_alignment || {});
        renderAdminOnlyPanel(data);
        splitVideoNo = isChzzk ? String(data.video_no || '') : '';
        if (splitViewToggleBtn) {
          splitViewToggleBtn.disabled = !splitVideoNo;
          splitViewToggleBtn.title = !isChzzk
            ? '이 원본은 장면 도구의 원본 링크에서 확인합니다.'
            : '타임라인 카드를 누르면 위쪽 플레이어가 그 장면으로 이동합니다';
        }
        if (!isChzzk) setSplitView(false, { silent: true });
        let savedSplit = '0';
        try { savedSplit = localStorage.getItem('reportAdmin.splitView') || '0'; } catch (_) {}
        if (savedSplit === '1' && splitVideoNo) setSplitView(true, { silent: true });
      }

      mdEditor.value = data.md;
      reportLastConfirmed = data;
      savedMd = data.md;
      normalReportMarkdown = typeof data.md === 'string' ? data.md : '';
      setDirty(false);
      renderManagerOutline(data);
      restoreDetailSceneSelection();
      updateDetailSceneLinks();
      const ctDisabled = data.md.includes('<!-- ct_disabled -->');
      ctEnabledCheckbox.checked = !ctDisabled;
      ctToggleRowEl.classList.toggle('disabled', ctDisabled);
      if (isBundle) ctToggleRowEl.style.display = 'none';
      publicLinkEl.href = data.public_report_url || '#';
      publicLinkEl.style.visibility = data.public_report_url ? 'visible' : 'hidden';
      previewTitleEl.textContent = data.title;
      previewInfoEl.textContent = isBundle
        ? `📦 번들 · VOD ${data.vod_count || 0}개`
        : `${data.video_no} · ${data.channel}`;
      setStatus(
        data.kind === 'manager_outline'
          ? '방송 목차 구조를 불러왔어요. 수정한 뒤 [목차 수정본 저장]을 누르세요.'
          : '불러오기 완료 — 본문 수정 후 [미리보기 갱신] 또는 [저장]',
        'ok',
      );
      mdEditor.readOnly = !!editorialReviewReadError;
      ['saveBtn', 'previewBtn', 'publishBtn'].forEach(id => {
        const control = document.getElementById(id);
        if (control) control.disabled = !!editorialReviewReadError;
      });
      if (editorialReviewReadError) {
        if (managerOutlineEditorEl) managerOutlineEditorEl.querySelectorAll('button, input, textarea, select').forEach(control => { control.disabled = true; });
        setStatus(editorialReviewReadError.message, 'warn');
      }
      previewReady.catch(() => {});
      renderStalenessBanner(data.staleness || {});
      const usefulness = document.getElementById('commentUsefulnessSection');
      if (usefulness) usefulness.hidden = true;
      const shortLinks = document.getElementById('reportShortLinksLink');
      if (shortLinks) shortLinks.hidden = true;
      if (data.capabilities?.publish === false) {
        publishBtn.disabled = true;
        publishBtn.hidden = true;
        const reason = '이 로컬 모듈은 편집·미리보기·저장만 지원합니다. 공개 반영은 별도 게시 도구에서 진행하세요.';
        publishBtn.title = reason;
        document.getElementById('publishHint').textContent = reason;
      }
      if (data.capabilities?.local_edit === true && data.capabilities?.publish === false) {
        ctEnabledCheckbox.disabled = true;
        ctToggleRowEl.style.display = 'none';
        const share = document.getElementById('reportShareToggle');
        if (share) share.disabled = true;
        if (document.querySelector('.app')?.dataset?.reportSurface === 'share') setReportSurface('read');
        if (sourceManifestLinkEl) { sourceManifestLinkEl.textContent = '원문 자막'; sourceManifestLinkEl.title = '이 보고서에 연결된 원본 자막을 확인합니다.'; }
        if (workEvidenceLinkEl) workEvidenceLinkEl.style.display = 'none';
      }
      if (data.capabilities?.cafe === false) {
        const reason = '이 로컬 모듈에는 카페·댓글 내보내기 연결이 없습니다. 편집 내용은 이 PC에 저장됩니다.';
        for (const panel of [naverCafePanelEl, chzzkCommentGroupEl]) {
          if (!panel) continue;
          panel.style.display = 'none';
          for (const control of panel.querySelectorAll('button')) {
            control.disabled = true;
            control.title = reason;
          }
        }
      }
    }

    function renderStalenessBanner(staleness) {
      let el = document.getElementById('staleness-banner');
      if (!el) {
        el = document.createElement('div');
        el.id = 'staleness-banner';
        el.style.cssText = 'padding:8px 12px;border-radius:6px;margin-bottom:8px;font-size:13px;display:none;';
        const header = document.querySelector('.sidebar .topbar') || document.querySelector('.sidebar');
        if (header) header.appendChild(el);
        else document.body.prepend(el);
      }
      if (!staleness.stale) { el.style.display = 'none'; return; }
      el.style.display = 'block';
      el.style.background = '#fff3cd';
      el.style.border = '1px solid #ffc107';
      el.style.color = '#664d03';
      const src = staleness.source || '';
      const at = staleness.at ? new Date(staleness.at).toLocaleString('ko-KR') : '';
      let msg;
      if (src.startsWith('bundle:')) {
        msg = `⚠️ 이 VOD가 포함된 번들(${src.replace('bundle:', '')})이 수정되었습니다.`;
      } else if (src.startsWith('vod:')) {
        msg = `⚠️ 이 번들에 포함된 개별 VOD(${src.replace('vod:', '')})가 수정되었습니다.`;
      } else {
        msg = '⚠️ 연동된 리포트가 수정되었습니다.';
      }
      if (at) msg += ` (${at})`;
      msg += ' — 내용을 확인하고 필요하면 이 리포트도 수정해주세요.';
      el.textContent = msg;
    }

    async function previewCurrent() {
      if (editorialReviewReadError) { setStatus(editorialReviewReadError.message, 'warn'); return; }
      if (!base) return;
      if (managerOutlineBusy) return;
      window.clearTimeout(managerOutlineSyncTimer);
      const previewSequence = ++managerOutlineSyncSequence;
      setStatus('미리보기 생성 중...');
      const data = await api('/api/preview', {
        method: 'POST',
        body: JSON.stringify({
          base,
          md: mdEditor.value,
          ct_disabled: !ctEnabledCheckbox.checked,
          structured_outline: collectManagerOutline(),
          editorial_review_packet: collectEditorialReviewPacket(),
        }),
      });
      if (previewSequence !== managerOutlineSyncSequence) return;
      previewFrame.srcdoc = data.html;
      if (data.structured_outline && managerOutlineContext) {
        managerOutlineMarkdownPending = false;
        managerOutlineState = JSON.parse(JSON.stringify(data.structured_outline));
        if (data.qg1_review_packet) managerEditorialPacket = JSON.parse(JSON.stringify(data.qg1_review_packet));
        hydrateManagerPointStories();
        managerOutlineState.highlights = managerEditorialHighlights(managerEditorialPacket, managerOutlineState.points || []);
        renderManagerOutlineNavigator(); renderManagerOutlineInspector(); renderManagerOutlineTimeline();
      }
      previewTitleEl.textContent = data.title || titleTextEl.textContent;
      if (typeof data.md === 'string') {
        mdEditor.value = data.md;
        setDirty(mdEditor.value !== savedMd);
      }
      if (data.marker_warnings && data.marker_warnings.length) {
        setStatus('⚠️ 마커 경고: ' + data.marker_warnings.join('; '), 'warn');
      } else {
        setStatus('미리보기 갱신 완료', 'ok');
      }
      renderAdminOnlyPanel(data);
    }

    async function saveCurrent() {
      if (editorialReviewReadError) { setStatus(editorialReviewReadError.message, 'warn'); return; }
      if (managerOutlineContext) return saveManagerOutline();
      return saveOrPublish(false);
    }

    // The shared detail page calls these entry points even in a local installation.
    async function publishCurrent() {
      throw new Error('이 로컬 모듈에서는 리포트를 공개할 수 없습니다.');
    }

    async function resumeActivePublishOperation() {
      return false;
    }

    async function saveOrPublish(willPublish, markdownOverride = null) {
      if (willPublish !== false) throw new Error('이 로컬 모듈에서는 리포트를 공개할 수 없습니다.');
      if (!base) return;
      assertReportSaveReady();
      const transactionMd = typeof markdownOverride === 'string' ? markdownOverride : mdEditor.value;
      const report = reportLastConfirmed || {};
      const attempt = {kind: 'save', structured: false, base, reportKind: report.kind,
        videoNo: String(report.video_no || ''), bundleId: String(report.bundle_id || ''), md: transactionMd,
        beforeMd: String(report.md || '')};
      const saveBtnEl = document.getElementById('saveBtn');
      const previewBtnEl = document.getElementById('previewBtn');
      const reloadBtnEl = document.getElementById('reloadBtn');
      return runBusyTask({
        title: '리포트 저장 중',
        message: '수정한 리포트를 이 PC에 저장하고 미리보기를 갱신합니다.',
        controls: [saveBtnEl, previewBtnEl, reloadBtnEl, mdEditor, ctEnabledCheckbox],
        returnFocusEl: saveBtnEl,
      }, async () => {
        reportSavePending = true;
        let committed = false;
        try {
        setStatus('저장 중...');
        const savePayload = {
          base,
          md: transactionMd,
          publish: false,
          expected_edit_revision: report.manager_edit_revision,
          ct_disabled: !ctEnabledCheckbox.checked,
        };
        let data = await api('/api/save', {
          method: 'POST',
          body: JSON.stringify(savePayload),
        });
        if (data.requires_destructive_confirmation) {
          const change = data.destructive_change || {};
          const confirmed = await confirmReportSaveAction('본문 축소 변경 확인',
            '본문 대부분이 사라집니다.\n\n'
            + '현재 ' + Number(change.before_chars || 0).toLocaleString() + '자 → 저장 후 '
            + Number(change.after_chars || 0).toLocaleString() + '자\n'
            + Number(change.removed_chars || 0).toLocaleString() + '자 삭제 · '
            + Number(change.remaining_percent || 0).toLocaleString() + '% 남음'
            + '\n\n확인하면 이 PC의 저장본이 축소됩니다.'
            + '\n\n취소하면 원본과 화면의 편집 내용을 유지합니다.', '검토한 로컬 변경 저장'
          );
          if (!confirmed) {
            setStatus('저장을 취소했습니다. 원본과 화면의 편집 내용은 그대로입니다.', 'warn');
            return;
          }
          setStatus('명시적 확인을 받아 저장을 다시 검증하는 중...');
          data = await api('/api/save', {
            method: 'POST',
            body: JSON.stringify({
              ...savePayload,
              destructive_confirmation_token: data.confirmation_token,
            }),
          });
          if (data.requires_destructive_confirmation) {
            setStatus('안전 확인이 만료되었거나 본문이 달라졌습니다. 원본은 그대로입니다. 다시 저장해 주세요.', 'err');
            return;
          }
        }
        if (data.blocked) {
          setStatus('🚫 저장 차단: ' + (data.message || (data.marker_warnings || []).join('; ')), 'err');
          return;
        }
        committed = validReportSaveAck(data, attempt) && (!report.manager_edit_revision ||
          (typeof data.manager_edit_revision === 'string' && data.manager_edit_revision.length > 0));
        if (!committed) throw Error('save_revision_ack_missing');
        await loadPreviewFrameHtml(`/api/saved-html?base=${encodeFrameParam(base)}&format=latest&t=${Date.now()}`);
        previewTitleEl.textContent = data.title || titleTextEl.textContent;
        if (typeof data.md === 'string') {
          if (typeof markdownOverride === 'string') normalReportMarkdown = data.md;
          else mdEditor.value = data.md;
        }
        savedMd = mdEditor.value;
        reportLastConfirmed = {...reportLastConfirmed, md: data.md, manager_edit_revision: data.manager_edit_revision};
        setDirty(false);
        if (data.marker_warnings && data.marker_warnings.length) {
          setStatus((data.message || '저장 완료') + ' ⚠️ ' + data.marker_warnings.join('; '), 'warn');
        } else {
          setStatus(data.message || '저장 완료', 'ok');
        }
        renderAdminOnlyPanel(data);
        return true;
        } catch (error) {
          if (committed) {
            reportSaveOutcome = {...attempt, checked: null, confirmed: true};
            setStatus('로컬 수정본은 저장됐습니다. 화면 갱신을 마치지 못했으며 저장을 반복하지 않습니다. 저장 결과 확인으로 현재 저장본을 읽으세요.', 'warn');
          } else holdReportSaveOutcome(attempt, error);
          throw error;
        } finally {
          reportSavePending = false;
          syncReportSaveRecovery();
        }
      }).finally(syncReportSaveRecovery);
    }
