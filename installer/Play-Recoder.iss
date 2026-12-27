; Play-Recoder — Windows 설치형 (Inno Setup 6)
;
; 빌드: installer/build_installer.py  (PyInstaller onedir → ISCC)
;   python installer/build_installer.py                 ← 실제 Setup.exe 빌드 (Windows)
;   python installer/build_installer.py --check         ← 묶음·스크립트 구조 점검 (어느 OS 에서나)
;
; 설치 위치: %LOCALAPPDATA%\Play-Recoder (관리자 권한 불필요, 사용자 계정 전용)
;   - onedir 묶음: Play-Recoder.exe (최상위) + _internal\...
;   - 바탕화면·시작 메뉴 바로가기는 작업(Tasks)에서 고를 수 있다.
;   - 업그레이드: 프로그램 파일(_internal·exe)만 바꾸고 사용자 데이터는 건드리지 않는다.
;   - 사용자 데이터(설정·플레이리스트·녹화·업로드·로그)는 지우지 않는다.
;     제거할 때 "사용자 데이터도 함께 삭제"를 묻고, 기본은 보존이다.
;
; 버전은 빌드 스크립트가 ISCC /DAppVersion=<version> 으로 넘긴다.

#ifndef AppVersion
  #define AppVersion "2.3.14"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\Play-Recoder"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

#define AppName "Play-Recoder"
#define AppExeName "Play-Recoder.exe"
#define AppPublisher "ju78young"
#define AppURL "https://github.com/ju78young/Play-Recoder"
#define AppIdValue "{{8E2C5D1B-6C0E-4C79-9B7A-5C7F5B0D2E41}"

[Setup]
AppId={#AppIdValue}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}/releases
DefaultDirName={localappdata}\Play-Recoder
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename=Play-Recoder-Setup-v{#AppVersion}
SetupIconFile=..\icon.ico
UninstallDisplayName={#AppName} {#AppVersion}
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=yes
RestartApplications=no
UsePreviousAppDir=yes
UsePreviousTasks=yes
DisableWelcomePage=no

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startmenuicon"; Description: "시작 메뉴에 Play-Recoder 바로가기 만들기"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; 업그레이드 때 예전 onedir 라이브러리(_internal)만 비운 뒤 새 묶음을 복사한다.
; 사용자 데이터(settings.json·playlists·recordings·uploads·logs 등)는 지우지 않는다.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
; onedir 최상위 실행 파일 + 내부 라이브러리만 설치한다. 사용자 데이터는 넣지 않는다.
Source: "{#SourceDir}\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; v2.4.0: 프론트엔드 모듈(static/js/switcher-state.js·preview-ab.js·audio-meter.js).
; 위 _internal\* recursesubdirs 에 이미 포함되지만, 빠지면 화면이 죽으므로 명시한다.
Source: "{#SourceDir}\_internal\static\js\*"; DestDir: "{app}\_internal\static\js"; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#SourceDir}\README-Windows.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\Play-Recoder"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"; Comment: "Play-Recoder — 방송 재생·PGM/PVW 스위처"; Tasks: startmenuicon
Name: "{group}\읽어보기"; Filename: "{app}\README-Windows.txt"; WorkingDir: "{app}"; Tasks: startmenuicon; Check: FileExists(ExpandConstant('{app}\README-Windows.txt'))
Name: "{group}\Play-Recoder 제거"; Filename: "{uninstallexe}"; Tasks: startmenuicon
Name: "{autodesktop}\Play-Recoder"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"; Comment: "Play-Recoder — 방송 재생·PGM/PVW 스위처"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "지금 Play-Recoder 실행"; Flags: nowait postinstall skipifsilent

[Code]
var
  RemoveUserData: Boolean;

function InstalledExePath: String;
begin
  Result := ExpandConstant('{app}\{#AppExeName}');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    // 설치형 표식 — server.py 가 앱 안 자동 업데이트(zip 덮어쓰기) 대신 Setup.exe 를 안내한다.
    SaveStringToFile(ExpandConstant('{app}\.installed-by-setup'), 'v{#AppVersion}', False);
    if IsTaskSelected('desktopicon') then
    begin
      // 서버 첫 실행 때 같은 바로가기를 다시 만들지 않도록 표식을 남긴다.
      SaveStringToFile(ExpandConstant('{app}\.desktop_shortcut_done'), InstalledExePath, False);
      DeleteFile(ExpandConstant('{app}\.no_desktop_shortcut'));
    end
    else
    begin
      // 사용자가 바탕화면 아이콘을 해제했으면 서버가 다시 만들지 않게 한다.
      SaveStringToFile(ExpandConstant('{app}\.no_desktop_shortcut'), '1', False);
      DeleteFile(ExpandConstant('{app}\.desktop_shortcut_done'));
    end;
  end;
end;

function InitializeUninstall(): Boolean;
var
  Answer: Integer;
begin
  RemoveUserData := False;
  Answer := MsgBox('Play-Recoder 설정·플레이리스트·녹화 파일도 함께 삭제할까요?' + #13#10 +
                   '아니오를 누르면 사용자 데이터는 그대로 남습니다.', mbConfirmation,
                   MB_YESNO or MB_DEFBUTTON2);
  RemoveUserData := (Answer = IDYES);
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
  begin
    // 설치 표식은 언제나 지운다(다시 설치하면 새로 쓴다).
    DeleteFile(ExpandConstant('{app}\.installed-by-setup'));
    DeleteFile(ExpandConstant('{app}\.desktop_shortcut_done'));
    DeleteFile(ExpandConstant('{app}\.no_desktop_shortcut'));
    if RemoveUserData then
    begin
      DelTree(ExpandConstant('{app}\playlists'), True, True, True);
      DelTree(ExpandConstant('{app}\recordings'), True, True, True);
      DelTree(ExpandConstant('{app}\uploads'), True, True, True);
      DelTree(ExpandConstant('{app}\logs'), True, True, True);
      DelTree(ExpandConstant('{app}\.update'), True, True, True);
      DeleteFile(ExpandConstant('{app}\settings.json'));
      DeleteFile(ExpandConstant('{app}\stream_key.txt'));
      DeleteFile(ExpandConstant('{app}\oauth_client.json'));
      DeleteFile(ExpandConstant('{app}\oauth_token.json'));
      DeleteFile(ExpandConstant('{app}\.update-result.txt'));
      // server.py 의 DATA_DIR(%APPDATA%\Play-Recoder)에 저장되는 플레이리스트 목록
      DelTree(ExpandConstant('{userappdata}\Play-Recoder'), True, True, True);
      RemoveDir(ExpandConstant('{app}'));
    end;
  end;
end;
