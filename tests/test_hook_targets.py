"""hook_targets.py: which files a hook payload touches, and whether it writes.

Most of this file is tables of commands with the plan each one must get. A
write read as a read lets the agent overwrite a web edit; a read taken for a
write blocks ordinary work, so both directions are pinned.

In the tables @P is the project "My Paper", @E the same path with an escaped
space, @B a project with [brackets] in its name, @O a folder outside and @T
the folder that holds them.
"""
import base64
import os
import pathlib
import random
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _env  # noqa: E402,F401
from overleaf_sync_now import cli, hook_targets  # noqa: E402

FILES = ("main.tex", "old.tex", "refs.bib", "sections/intro.tex", "sections/methods.tex", "notes.txt",
         "fig.pdf", "fix.py")

# Commands that write no LaTeX file, run in the project.
READS = r"""
cat main.tex
cat main.tex | jq -Rs length
cat main.tex >&-
cat main.tex > "/tmp/copy.txt"
cat <main.tex | wc -w
cat main.tex; echo '---'; cat refs.bib
cat /tmp/x.txt main.tex 2>/dev/null
head -20 refs.bib
sed -n '1,30p' main.tex
sed 's/don'\''t/do not/' main.tex | head
awk '$1 > 5 {print}' main.tex
awk '$1 > $2' main.tex
sort refs.bib | uniq -c
uniq main.tex > /tmp/out.txt
comm -12 <(sort old.tex) <(sort main.tex)
diff <(cat main.tex) main.tex
nl -ba main.tex | tail -5
tac main.tex | head
md5 main.tex
shasum main.tex
file main.tex; stat main.tex; wc -w main.tex
echo "see main.tex"
printf '%s\n' "-> main.tex"; cat main.tex
echo 'a > main.tex'
echo "it's > main.tex"
echo a \> main.tex
n=$(grep -c cite main.tex); echo $n
grep -n foo main.tex > /tmp/out-$$.txt
grep -rn foo --include='*.tex' .
grep 'don'\''t' main.tex
grep "a|b; c" main.tex && echo yes
! grep -q foo main.tex
find . -name '*.tex'
find . -name '*.tex' | xargs wc -w
find . -name '*.tex' -print0 | xargs -0 grep -n 'TODO'
find . -name '*.tex' -exec grep -l foo {} +
ls *.tex
ls *.tex | while read f; do echo $f; done
for f in *.tex; do wc -w "$f"; done
for f in main.tex sections/*.tex; do echo "=== $f ==="; cat "$f"; done
if grep -q cite main.tex; then echo y; else echo n; fi
[[ -f main.tex ]] && echo y
[[ -f main.tex && a > b ]] && echo y
[ -f main.tex ] && echo y
case "$1" in a|b) cat main.tex ;; *) echo no ;; esac
{ head -5 main.tex; tail -5 main.tex; }
(cd sections && cat intro.tex)
time latexmk -pdf main.tex
timeout 120 latexmk -pdf main.tex
gtimeout -k 5 60 pdflatex main.tex
nohup latexmk -pvc -pdf main.tex > /tmp/l.log 2>&1 &
command -v latexmk && latexmk -pdf main.tex
env TEXINPUTS=.: pdflatex main.tex
TEXINPUTS=.: pdflatex main.tex
export TEXINPUTS=.:styles: && pdflatex main.tex
set -e; pdflatex main.tex
sleep 2; cat main.tex
mkdir -p build && pdflatex -output-directory=build main.tex
rm -f main.aux main.bbl && latexmk -pdf main.tex
latexmk -pdf main.tex
latexmk -pdf main.tex | tee build.log
latexmk -pdf main.tex 2>&1 | tail -20
pdflatex main.tex >/dev/null 2>&1 && echo OK || (tail -30 main.log; exit 1)
tectonic main.tex
tectonic -X compile main.tex --outdir build
latexmk -pdf main.tex && pdftotext main.pdf - | head -50
latexmk -pdf main.tex && pdftoppm -r 80 -png main.pdf page && open page-1.png
chktex main.tex; texcount main.tex; lacheck main.tex
biber main && pdflatex main.tex
git diff main.tex
git --no-pager diff main.tex
git -C . diff main.tex
git -c color.ui=never diff main.tex
git --git-dir .git log -p main.tex | head -50
git rev-parse HEAD && git diff --stat main.tex
git stash list; git diff main.tex
git show HEAD:main.tex
git checkout -- fig.pdf && latexmk main.tex
git add main.tex && git commit -m 'edit intro'
git add -A && git commit -m "Fix main.tex" && git push
cp main.log main.tex.bak
cp fig.pdf figures.pdf; cat main.tex
bash -c 'cat main.tex'
echo `cat main.tex`
echo $(( $(wc -l < main.tex) + (2 * 3) ))
if (( $(grep -c foo main.tex) > 3 )); then echo many; fi
tmp=$(mktemp); pdflatex main.tex > "$tmp" 2>&1; tail "$tmp"
T=$(mktemp -d) && latexmk -outdir="$T" main.tex; rm -rf "$T"
trap 'rm -f /tmp/x' EXIT; pdflatex main.tex
rm -rf _minted* build/; latexmk main.tex
time -p latexmk main.tex
overleaf-sync-now sync && cat main.tex
pandoc main.tex -t plain | wc -w
latexmk main.tex; touch build.log; chmod +x fix.py
git checkout -b draft2 && cat main.tex
awk '/"/ {print $1}' refs.bib
rm !(main).aux; cat main.tex
fd '\.tex$'
fd -e tex . sections | head
fd -e tex -x wc -l; ls main.tex
fd -e tex . sections -X grep -n TODO; ls main.tex
uplatex main.tex && dvipdfmx main.dvi && xdg-open main.pdf
xetex main.tex; vale main.tex; checkcites main.aux
codespell -L ans main.tex sections/
log() { echo "[$(date)] $*"; }; log start; latexmk main.tex; log done
LOG=/tmp/b.log; log() { echo "$*" | tee -a "$LOG" >> "$LOG.2"; }; log start; latexmk main.tex; log done
function count() { grep -c "$1" main.tex; }; for k in a b; do echo "$k $(count "$k")"; done
show() { wc -l "$1"; }; export -f show; ls *.tex | xargs -I{} bash -c 'show {}'
tree -P '*.tex' --prune
ulimit -t 60; pdflatex main.tex
expr $(grep -c foo main.tex) + 1
echo "$(wc -w < main.tex) * 2" | bc
yes "" | pdflatex main.tex
printenv PATH; tput bold; grep foo main.tex
perl -ne 'print "$.: $_" if /foo/' main.tex
perl -0777 -ne 'while (/cite\{([^}]*)\}/g) { print "$1\n" }' main.tex | sort -u
perl -MList::Util=sum -lane 'print scalar @F' main.tex
ruby -ne 'puts $_ if /foo/' main.tex
detex main.tex | aspell list | sort -u
aspell --mode=tex -l en list < main.tex
hunspell -l -t main.tex | sort -u
latexindent main.tex | diff main.tex -
xxd main.tex | head
curl -sLH "Accept: x" https://doi.org/10.1/x | tee /tmp/x.txt; grep smith refs.bib
wget -qO- https://example.org/api | grep -c main.tex
gh pr create --title Fix --body "Updates main.tex"
gh pr diff 12 | grep main.tex
source ~/.zshrc; latexmk -pdf main.tex
. venv/bin/activate && pdflatex main.tex
python3 --version; pdflatex main.tex
tlmgr install booktabs; pdflatex main.tex
epstopdf fig.eps && pdflatex main.tex
git init && git add main.tex
git restore --staged main.tex
git worktree list; git ls-remote; git for-each-ref; git diff main.tex
git archive -o /tmp/x.zip HEAD main.tex
git clone https://example.org/x.git && cat main.tex
tar --exclude='*.aux' -czf /tmp/x.tgz main.tex
tar -cf - *.tex | tar -tf -
tar -xzf paper.tgz -O main.tex | diff - main.tex
unzip -l src.zip | grep main.tex
unzip -p src.zip main.tex | diff - main.tex
awk '{ if (seen[$1]++) print "twice " $1 > "/dev/stderr" }' main.tex
git rm --cached main.tex
find . -name '*.aux' -delete; ls main.tex
find . -type f \( -name '*.aux' -o -name '*.log' \) -delete && latexmk -pdf main.tex
find . -name '*.aux' -exec rm -f {} +; cat main.tex
""".strip().split("\n") + [
    "# look at the intro\ngrep -n intro main.tex",
    "# Check the abstract, don't edit\nsed -n '1,30p' main.tex\n\n# And the bib\nhead -20 refs.bib",
    "latexmk -pdf \\\n  main.tex",
    "cat main.tex |\n  grep foo |\n  head",
    "cat main.tex # it's here > main.tex",
    'git commit -m "$(cat <<\'EOF\'\nDrop old.tex\nIt isn\'t used\nEOF\n)"',
    "cat > notes.md <<'EOF'\nsee main.tex\nEOF",
    "cat main.tex <<EOF\n$(date)\nEOF",
]

# (command, LaTeX files it names, flags). Flags: "whole" when the text does not
# show every file it writes, "in-place" when it only edits, appends or deletes.
WRITES = [
    # redirections
    ("echo x > main.tex", "main.tex", ""),
    ("echo x >main.tex", "main.tex", ""),
    ("echo x >| main.tex", "main.tex", ""),
    ("echo x &> main.tex", "main.tex", ""),
    ("echo x >&main.tex", "main.tex", ""),
    ("ls nope 2> main.tex", "main.tex", ""),
    ("> main.tex", "main.tex", ""),
    (": > main.tex", "main.tex", ""),
    ("echo x >> main.tex", "main.tex", "in-place"),
    ("echo x >> main.tex; echo y > old.tex", "main.tex|old.tex", ""),
    ("cat a > main.tex", "main.tex", ""),
    ("(cat a > main.tex)", "main.tex", ""),
    ("{ cat a; } > main.tex", "main.tex", ""),
    ("(cd sections && cat a > intro.tex)", "sections/intro.tex", ""),
    ('cat a > "sections"/intro.tex', "sections/intro.tex", ""),
    ("cat a > 'sections/'\"intro\".tex", "sections/intro.tex", ""),
    ("cat a > sections\\/intro.tex", "sections/intro.tex", ""),
    ("cat a > ./sections/../main.tex", "sections/../main.tex", ""),
    ("cat old.tex | sed 's/x/y/' >main.tex", "old.tex|main.tex", ""),
    ("cat a > new.tex", "new.tex", ""),
    ('cat a > "my new.tex"', "my new.tex", ""),
    ("jq . a > main.tex", "main.tex", ""),
    ("cat a > main.tex; # it's", "main.tex", ""),
    # heredocs: the body is data
    ("cat >main.tex<<'EOF'\nEOF", "main.tex", ""),
    ("cat > main.tex <<'EOF'\n\\input{sections/intro.tex} don't\n\\bibliography{refs.bib}\nEOF", "main.tex", ""),
    ("cat >> main.tex <<'EOF'\n% this came from old.tex\nEOF", "main.tex", "in-place"),
    ("cat <<EOF > main.tex\nLet $x$ be `quoted' and $(x+y)$ \\input{old.tex}\nEOF", "main.tex", ""),
    ("cat <<-\tEOF > main.tex\n\ta\n\tEOF\necho 'x' > old.tex", "main.tex|old.tex", ""),
    ("cat <<'EOF' | tee sections/new.tex\n\\input{sections/intro.tex}\nEOF", "sections/new.tex", ""),
    ("cat > main.tex <<EOF\n$(sed -i s/a/b/ old.tex)\nEOF", "main.tex|old.tex", ""),
    ("cat > @E/main.tex <<'EOF'\n\\section{Intro}\nEOF", "main.tex", ""),
    ("cat > notes.md <<'EOF'\nx\nEOF\nsed -i '' s/a/b/ main.tex", "main.tex", "in-place"),
    # quotes, escapes and comments that used to hide the write behind them
    ("grep 'don'\\''t' main.tex; sed -i '' s/a/b/ main.tex", "main.tex", "in-place"),
    ("grep don\\'t main.tex; sed -i '' 's/a/b/' main.tex", "main.tex", "in-place"),
    ("sed 's/don'\\''t/do not/' main.tex | head; sed -i '' 's/a/b/' main.tex", "main.tex", "in-place"),
    ('echo "it\'s"; cp a main.tex; echo "it\'s"', "main.tex", ""),
    ("cat main.tex # what's here\ncp a main.tex # it's new", "main.tex", ""),
    ("grep foo main.tex # it's here\ncp a main.tex\necho 'ok'", "main.tex", ""),
    ("# don't forget main.tex\ncp a main.tex\necho 'done'", "main.tex", ""),
    ("echo 'foo\n# bar'; cp a main.tex; echo 'x'", "main.tex", ""),
    ("echo a#b; cp a main.tex", "main.tex", ""),
    ("cat a > @E/main.tex", "main.tex", ""),
    ("cp a \\\n  main.tex", "main.tex", ""),
    ("echo $'don\\'t'; cp a main.tex", "main.tex", ""),
    # in place
    ("sed -i '' 's/foo/bar/' main.tex", "main.tex", "in-place"),
    ("sed -i.bak 's/foo/bar/' main.tex", "main.tex", "in-place"),
    ("sed -I '' 's/foo/bar/' main.tex", "main.tex", "in-place"),
    ("sed -Ei 's/foo/bar/' main.tex sections/intro.tex", "main.tex|sections/intro.tex", "in-place"),
    ("sed --in-place 's/foo/bar/' main.tex", "main.tex", "in-place"),
    ("sed -i '' '/input{old.tex}/d' main.tex", "main.tex", "in-place"),
    ("sed -i '' 's/old.tex/new.tex/' main.tex", "main.tex", "in-place"),
    ("sed -i '' 's/a/b/' *.tex", "main.tex|old.tex", "in-place"),
    ("sed -i '' 's/a/b/' {main,old}.tex", "main.tex|old.tex", "in-place"),
    ("sed 's/a/b/w main.tex' notes.txt", "main.tex", ""),
    ("perl -pi -e 's/a/b/' main.tex", "main.tex", "in-place"),
    ("perl -i.bak -0777 -pe 's/a/b/' main.tex", "main.tex", "in-place"),
    ("gawk -i inplace '{print}' main.tex", "main.tex", "in-place"),
    ("awk '{print > FILENAME}' main.tex", "main.tex", "whole"),
    ("awk '{gsub(/a/,\"b\")}1' main.tex > /tmp/t && mv /tmp/t main.tex", "main.tex", ""),
    ("echo x | tee main.tex", "main.tex", ""),
    ("echo x | tee -a main.tex", "main.tex", "in-place"),
    ("sort -uo main.tex old.tex", "main.tex|old.tex", ""),
    ("uniq old.tex main.tex", "main.tex|old.tex", ""),
    ("awk '/\"/ {next} {print > \"main.tex\"}' notes.txt", "main.tex", "whole"),
    ("awk '{print $0 \\\n> \"main.tex\"}' notes.txt", "main.tex", "whole"),
    ("awk -f - a <<'EOF'\n{ print > \"main.tex\" }\nEOF", "main.tex", "whole"),
    ("sed -n 'wmain.tex' notes.txt", "main.tex", ""),
    ("sed -n 'w@P/main.tex' notes.txt", "main.tex", ""),
    ("pandoc notes.txt -omain.tex", "main.tex", ""),
    ("pandoc -so main.tex notes.txt", "main.tex", ""),
    ("touch main.tex", "main.tex", ""),
    ("biber --tool --output-align --output-file=refs.bib refs.bib", "refs.bib", ""),
    ("git diff --output main.tex", "main.tex", ""),
    ("pdftotext main.pdf main.tex", "main.tex", ""),
    # copies
    ("cp a main.tex", "main.tex", ""),
    ("cp /nowhere/main.tex .", "/nowhere/main.tex|main.tex", ""),
    ("cp old.tex sections", "old.tex|sections/old.tex", ""),
    ("cp old.tex sections/", "old.tex|sections/old.tex", ""),
    ("cp -t sections old.tex main.tex", "old.tex|main.tex|sections/old.tex|sections/main.tex", ""),
    ("cp *.tex sections/", "old.tex|main.tex|sections/old.tex|sections/main.tex", ""),
    ("mv old.tex sections/", "old.tex|sections/old.tex", ""),
    ("for f in old.tex x.tex; do cp $f main.tex; done", "old.tex|x.tex|main.tex", ""),
    ("for f in x.txt $(ls *.tex); do cp a $f; done", "main.tex|old.tex", "whole"),
    ("mv main.tex main_v1.tex", "main.tex|main_v1.tex", ""),
    ("mv main.tex main.bak", "main.tex", "in-place"),
    ("install -m 644 old.tex sections", "old.tex|sections/old.tex", ""),
    ("rsync -a old.tex sections/", "old.tex|sections/old.tex", ""),
    ("cd sections && cp /nowhere/main.tex ../", "/nowhere/main.tex|sections/../main.tex", ""),
    ("python3 x.py; cp -r sections /tmp; cp a main.tex", "main.tex", "whole"),
    ("mkdir t; cp a t/x; cp -R t/. .; cat main.tex", "main.tex", "whole"),
    ("cp /nowhere/main.{bib,tex} .", "/nowhere/main.bib|/nowhere/main.tex|main.bib|main.tex", ""),
    # nested and wrapped commands
    ("echo $(sed -i '' 's/a/b/' main.tex)", "main.tex", "in-place"),
    ('echo "$(cp a main.tex)"', "main.tex", ""),
    ("echo `cp a main.tex`", "main.tex", ""),
    ("echo $(echo $(cp a main.tex))", "main.tex", ""),
    ("cat old.tex > >(tee main.tex)", "main.tex|old.tex", ""),
    ("for f in $(cp a main.tex); do echo $f; done", "main.tex", ""),
    ("while cp a main.tex; do sleep 1; done", "main.tex", ""),
    ("if true; then cp a main.tex; fi", "main.tex", ""),
    ("[[ -f main.tex ]]&& cp a main.tex", "main.tex", ""),
    ("case $x in (a) cp a main.tex;; esac", "main.tex", ""),
    ("case x in a) cat old.tex;; b) cp a main.tex;; esac", "main.tex|old.tex", ""),
    ("f() { cp a main.tex; }", "main.tex", ""),
    ("for case in a b; do cp a main.tex; done", "main.tex", ""),
    ("for d in nowhere sections; do cd $d; cp a intro.tex; done", "sections/intro.tex|intro.tex", ""),
    ('for d in */; do cp a "${d}intro.tex"; done', "sections/intro.tex", ""),
    ('for d in ./*/; do sed -i s/a/b/ "$d"intro.tex; done', "sections/intro.tex", "in-place"),
    ('for d in "$PWD"/*/; do cp a "${d}intro.tex"; done', "sections/intro.tex", ""),
    ("shopt -s extglob; rm !(main).tex", "", "whole in-place"),
    ("eval 'cd sections'; cp ../a intro.tex", "sections/intro.tex", ""),
    ("(cd sections); cp a main.tex", "main.tex", ""),
    ("for i in 1 2; do cp a main.tex; cd sections; done", "main.tex", "whole"),
    ("f=x.txt; for i in 1 2; do cp a $f; f=main.tex; done", "main.tex", "whole"),
    ("env -S 'cp a main.tex'", "", "whole"),
    ("trap 'cp a main.tex' EXIT", "main.tex", ""),
    ("x=$((cp a main.tex); cp a old.tex)", "main.tex|old.tex", ""),
    ("x=$((true); cp a old.tex)", "old.tex", "whole"),
    ("x=$(((cd sections && cp ../a intro.tex) || echo no))", "sections/intro.tex", ""),
    ("function f { cp a main.tex; }", "main.tex", ""),
    ("bash -c 'cat a > main.tex'", "main.tex", ""),
    ("bash -lc \"cd sections && sed -i s/a/b/ intro.tex\"", "sections/intro.tex", "in-place"),
    ("eval 'cat a > main.tex'", "main.tex", ""),
    ("echo 'cp a main.tex' | sh", "main.tex", ""),
    ("bash <<'EOF'\ncp a main.tex\nEOF", "main.tex", ""),
    ("timeout -k 5 10 cp a main.tex", "main.tex", ""),
    ("sudo -u me cp a main.tex", "main.tex", ""),
    ("env X=1 cp a main.tex", "main.tex", ""),
    ("find . -name intro.tex -exec sed -i '' s/a/b/ {} \\;", "", "whole in-place"),
    ("find . -name '*.tex' -exec sh -c 'cp a \"$1\"' _ {} \\;", "", "whole"),
    ("find . -fls main.tex", "main.tex", ""),
    ("ls *.tex | xargs sed -i '' 's/a/b/'", "main.tex|old.tex", "whole in-place"),
    ("ls *.tex | xargs -I{} cp a {}", "main.tex|old.tex", "whole"),
    ("sh -c 'cp a \"$1\"' sh main.tex", "main.tex", "whole"),
    # variables and substitutions
    ('D="@P"; cat a > "$D/main.tex"', "main.tex", ""),
    ('D="@P"; cat a > "$D"/main.tex', "main.tex", ""),
    ('cat a > "$PWD/main.tex"', "main.tex", ""),
    ('cat a > "$(pwd)/main.tex"', "main.tex", ""),
    ("F=main; cat a > $F.tex", "main.tex", ""),
    ("F=main.tex; G=$F; cat a > ${G}", "main.tex", ""),
    ("for n in intro methods; do cat a > sections/$n.tex; done",
     "sections/intro.tex|sections/methods.tex", ""),
    ('for f in *.tex; do sed -i s/a/b/ "$f"; done', "main.tex|old.tex", "in-place"),
    ("cat a | tee sections/{intro,methods}.tex", "sections/intro.tex|sections/methods.tex", ""),
    ('cat a > "${F}.tex"', "", "whole"),
    ('cat main.tex | tee "$F"', "main.tex", "whole"),
    ("cat new.txt > `ls *.tex`", "main.tex|old.tex", "whole"),
    ('cat a > "$(git rev-parse --show-toplevel)/main.tex"', "", "whole"),
    ("cat a > nowhere/main.tex", "nowhere/main.tex", "whole"),
    ("cd nowhere; cat a > main.tex", "main.tex", "whole"),
    ("cat a > {a..z}.tex", "", "whole"),
    ("cat a > 'main.tex", "main.tex", "whole"),
    # scripts and programs nobody knows
    ("python3 fix.py --ext=.tex", "", "whole"),
    ("python3 fix.py main.tex", "main.tex", ""),
    ("python3 fix.py main.tex new.tex", "main.tex", "whole"),
    ("python3 -c \"open('main.tex','w').write('x')\"", "main.tex", ""),
    ("python3 - <<'EOF'\nopen('main.tex','w').write('x')\nEOF", "main.tex", ""),
    ("cat <<'EOF' | python3 -\nopen('main.tex','w').write('x')\nEOF", "main.tex", ""),
    ("python3 - <<'EOF'\ns=open('main.tex').read().replace('\\\\input{old.tex}','')\n"
     "open('main.tex','w').write(s)\nEOF", "main.tex", ""),
    ("python3 - <<'EOF'\ns = open('main.tex').read()\ns += r\"\"\"\nA random walk (it is persistent).\n\"\"\"\n"
     "open('main.tex', 'w').write(s)\nEOF", "main.tex", ""),
    ("python3 - <<'EOF'\nfrom pathlib import Path\nPath('main.tex').write_text('x')\n"
     "Path('sections/new.tex').write_text('x')\nEOF", "main.tex", "whole"),
    ("python3 - <<'EOF'\nfrom pathlib import Path\nfor f in Path('.').rglob('*.tex'):\n"
     "    f.write_text('x')\nEOF", "", "whole"),
    ("python3 - <<'EOF'\nfor n in ['intro','methods']:\n    open(f'sections/{n}.tex','w')\nEOF", "", "whole"),
    ("python3 - <<'EOF'\nfrom pathlib import Path\nt = Path('main.tex').read_text()\n"
     "for p in Path('sections').iterdir():\n    p.write_text(t)\nEOF", "main.tex", "whole"),
    # "<0.001" is no file that perl opens, "<main.tex" is one
    ("python3 - <<'E'\np = '<0.001' if q else '> 0.1'\nopen('main.tex', 'w').write(p)\nE", "main.tex", ""),
    ("Rscript - <<'E'\np <- ifelse(p < 0.001, \"<0.001\", p)\nprint(xtable(p), file = \"main.tex\")\nE", "main.tex", ""),
    ("node -e \"s = '<b>$x</b>'; fs.writeFileSync('main.tex', s)\"", "main.tex", ""),
    ("perl -e 'open(F, \"<main.tex\"); open(G, \"> old.tex\")'", "main.tex|old.tex", "whole"),
    ("perl -e '$f = \"old.tex\"; open(F, \">$f\"); open(G, \">${f}x\")'", "old.tex", "whole"),
    ("aspell -c main.tex", "main.tex", ""),
    ("xxd -r /tmp/h main.tex", "main.tex", ""),
    ("arara main.tex", "main.tex", ""),
    ("latexindent -w main.tex", "main.tex", ""),
    ("pandoc notes.txt -o new.tex", "new.tex", ""),
    ("unzip src.zip; cat main.tex", "main.tex", "whole"),
    ("find . -name '*.aux' -o -delete; ls main.tex", "main.tex", "whole in-place"),
    ("find . -delete -name '*.aux'; ls main.tex", "main.tex", "whole in-place"),
    ("find . ! -name '*.aux' -delete; ls main.tex", "main.tex", "whole in-place"),
    ("find . -name '*.aux' -o -type f -delete; ls main.tex", "main.tex", "whole in-place"),
    ("find . \\( -name '*.aux' -o -name 'main*' \\) -delete; ls main.tex", "main.tex", "whole in-place"),
    ("find . -name '*.aux' -exec cp {} main.tex \\;", "main.tex", ""),
    ("find . -name '*.txt' -exec mv {} {}.tex \\;", "", "whole"),
    # readers with an option that writes
    ("fd -e tex -x sed -i s/a/b/; ls main.tex", "main.tex", "whole"),
    ("fd -e tex -Hx rm; ls main.tex", "main.tex", "whole"),
    ("codespell -wq3 main.tex", "main.tex", ""),
    # functions that write, or may write
    ("e() { sed -i '' \"$@\"; }; e s/a/b/ main.tex", "main.tex", ""),
    ("e() { sed \"$@\"; }; e -i '' s/a/b/ main.tex", "main.tex", ""),
    ('run() { echo "+ $*"; "$@"; }; run rm main.tex', "main.tex", "whole"),
    ('w() { cat > "$1"; }; w main.tex < a.txt', "main.tex", "whole"),
    ('f() { find . "$@"; }; f -delete; ls main.tex', "main.tex", "whole"),
    ("e() { sed -i '' s/a/b/ \"$1\"; }; export -f e; ls main.tex | xargs -I{} bash -c 'e {}'", "main.tex", "whole"),
    ("log main.tex; log() { echo hi; }", "main.tex", ""),
    ('F=a.log; w() { echo x > "$F"; }; F=main.tex; w', "main.tex", "whole"),
    ('C=cat; w() { $C main.tex; }; C=rm; w', "main.tex", "whole"),
    ("tree -o main.tex", "main.tex", ""),
    ("curl -s https://example.org/x -o refs.bib", "refs.bib", ""),
    ("curl -sLO https://example.org/main.tex", "main.tex", ""),
    ("wget https://example.org/main.tex", "main.tex", ""),
    ("xxd a main.tex", "main.tex", ""),
    ("perl -ne 'open(F, \">main.tex\"); print F' a", "main.tex", "whole"),
    ("perl -MFile::Slurp -ne 'write_file(\"main.tex\", $_)' a", "main.tex", ""),
    ("perl -i fix.pl main.tex", "main.tex", ""),
    ("gh pr checkout 3; cat main.tex", "main.tex", "whole"),
    ("arch -arm64 cp a main.tex", "main.tex", ""),
    ("source fix.sh; cat main.tex", "main.tex", "whole"),
    ("git restore --staged --worktree main.tex", "main.tex", ""),
    ("tar --keep-newer-files -xzf x.tgz; cat main.tex", "main.tex", "whole"),
    ("tar xf x.tar -C sections; cat main.tex", "main.tex", "whole"),
    # git
    ("git checkout -- main.tex", "main.tex", ""),
    ("git -C . checkout main.tex", "main.tex", ""),
    ("git --git-dir x checkout main.tex", "main.tex", ""),
    ("git checkout HEAD~1 -- main.tex", "main.tex", ""),
    ("git restore main.tex", "main.tex", ""),
    ("git stash && cat main.tex", "main.tex", "whole"),
    ("git checkout v1.2; head main.tex", "main.tex", "whole"),
    ("git apply fix.patch && cat main.tex", "main.tex", "whole"),
    ("git mv old.tex new.tex", "old.tex|new.tex", ""),
    # deletes
    ("rm old.tex", "old.tex", "in-place"),
    ("rm *.tex", "main.tex|old.tex", "in-place"),
    ("git rm old.tex", "old.tex", "in-place"),
    ("find . -name old.tex -delete", "old.tex", "in-place"),
    ("find . -name '*.tex' -delete", "", "whole in-place"),
    ("rm -rf sections; ls *.tex", "sections/intro.tex|sections/methods.tex|main.tex|old.tex", "in-place"),
    ("rm notes.txt > old.tex", "old.tex", ""),
]

# (command, kind, files it names, folders as name or name+ when it may write
# there), run in a folder outside the project.
OUTSIDE = [
    ('cat a > "@P/main.tex"', "write", "@P/main.tex", ""),
    ("cat a > @E/main.tex", "write", "@P/main.tex", ""),
    ('cat a > "@P"/main.tex', "write", "@P/main.tex", ""),
    ('cat a > "@B/main.tex"', "write", "@B/main.tex", ""),
    ('cd "@B" && sed -i s/a/b/ main.tex', "write", "@B/main.tex", "@B+"),
    ('wc -w "@B"/*.tex', "read", "@B/main.tex|@B/old.tex", "@B"),
    ('cd "@P" && cat a > main.tex', "write", "@P/main.tex", "@P+"),
    ('(cd "@P" && cat a > main.tex)', "write", "@P/main.tex", "@P+"),
    ('{ cd "@P"; cat a > main.tex; }', "write", "@P/main.tex", "@P+"),
    ('if cd "@P"; then cat a > main.tex; fi', "write", "@P/main.tex|main.tex", "@P+"),
    ('pushd "@P" && cat a > main.tex', "write", "@P/main.tex", "@P+"),
    ('cd "@P" && cd sections && cat a > intro.tex', "write", "@P/sections/intro.tex", "@P|@P/sections+"),
    ('set -e; mkdir -p t; cd "@P"; cat a > main.tex', "write", "@P/main.tex", "@P+"),
    ('cd -- "@P"\ncat main.tex', "read", "@P/main.tex", "@P"),
    ('{ cd "@P"; cat main.tex; }', "read", "@P/main.tex", "@P"),
    ('P="@P"; cat a > "$P/main.tex"', "write", "@P/main.tex", "@P+"),
    ('P=@E; sed -i s/a/b/ $P/main.tex', "write", "@P/main.tex", "@P+"),
    ('P="@P"\ncd "$P"\ncat a > main.tex', "write", "@P/main.tex", "@P+"),
    ('P="@P"; cat "$P"/main.tex', "read", "@P/main.tex", "@P"),
    ('for f in main; do cat a > "@P/$f.tex"; done', "write", "@P/main.tex", ""),
    ('git -C "@P" checkout -- main.tex', "write", "@P/main.tex", "@P+"),
    ('ln -s "@P" paper && cp draft.tex paper/main.tex', "write", "draft.tex|paper/main.tex", "@P+"),
    ('git -C "@P" diff main.tex', "read", "@P/main.tex", "@P"),
    ('cp draft.tex "@P/"', "write", "draft.tex|@P/draft.tex", ""),
    ('cp draft.tex "@P"', "write", "draft.tex|@P/draft.tex", ""),
    ("cp draft.tex @E/", "write", "draft.tex|@P/draft.tex", ""),
    ('mv draft.tex "@P"', "write", "draft.tex|@P/draft.tex", ""),
    ('cp build/*.tex "@P/"', "write", "build/tab.tex|@P/tab.tex", "@O/build"),
    ('rsync -a --include="*.tex" build/ "@P/"', "write", "@P/tab.tex|@P/build/tab.tex", "@O/build"),
    ('rsync -a --delete --include="*.tex" build/ "@P/"', "write", "", "@O/build|@P+"),
    ('rsync -av /nowhere/*.tex "@P/"', "write", "", "@P+"),
    ('find "@P" -name "*.tex" -exec sed -i s/a/b/ {} +', "write", "", "@P+"),
    ('find "@P" -name "*.tex"', "read", "", "@P"),
    ('grep -rn foo "@P" --include="*.tex"', "read", "", "@P"),
    ('rg foo "@P"', "read", "", "@P"),
    ('python3 make.py --out /nowhere/x.tex --ref "@P"', "write", "", "@P+"),
    ('python3 make.py --ext=.tex --out "@P"', "write", "", "@P+"),
    ('make -C "@P" main.tex', "write", "@P/main.tex", "@P+"),
    ("python3 - <<'EOF'\nroot = '@P'\nopen(f'{root}/main.tex','w')\nEOF", "write", "", "@P+"),
    # the folder is in the text, the file name is not
    ('cp a "@P/$n.tex"', "write", "", "@P+"),
    ('while read n; do cp a "@P/sections/$n.tex"; done < list', "write", "", "@P/sections+"),
    ('xargs -I{} cp a "@P/{}" <<< main.tex', "write", "", "@P+"),
    ("cp a \"@P\"/new-*.tex", "write", "", "@P+"),
    ('find "@P" -name "*.tex" | while read -r f; do sed -i s/a/b/ "$f"; done', "write", "", "@P+"),
    ('grep -rl foo "@P" --include="*.tex" | xargs sed -i s/a/b/', "write", "", "@P+"),
    ('echo "@P" | while read d; do cp a "$d/main.tex"; done', "write", "", "@P+"),
    ('while read d; do cp a "$d/main.tex"; done <<EOF\n@P\nEOF', "write", "", "@P+"),
    # a script that writes a file that is not here yet
    ("python3 -c \"open('@P/new.tex', 'w')\"", "write", "", "@P+"),
    ("python3 - <<'E'\nPath('@P/sections/new.tex').write_text('x')\nE", "write", "", "@P/sections+"),
    ('python3 make.py --output "@P/new.tex"', "write", "", "@P+"),
    # a wildcard in the folder, and $(dirname FILE)
    ('cd "@T"/My* && cp a main.tex', "write", "@P/main.tex", "@P+"),
    ('cd "@T"/M*/sections/ && sed -i s/a/b/ intro.tex', "write", "@P/sections/intro.tex", "@P/sections+"),
    ('cd "@T"/No* && cp a main.tex', "write", "main.tex", "@T+"),
    ('cd "@T/$NAME" && cp a main.tex', "write", "main.tex", "@T+"),
    ('cp draft.tex "@T"/My*/', "write", "draft.tex|@P/draft.tex", ""),
    ('cp draft.tex "@T"/My*', "write", "draft.tex|@P/draft.tex", ""),
    ('rsync -a draft.tex "@T"/No*/', "write", "draft.tex", "@T+"),
    ('git -C "@T"/My* checkout -- main.tex', "write", "@P/main.tex", "@P+"),
    ('cd "$(dirname "@P/old.tex")" && cp a main.tex', "write", "@P/old.tex|@P/main.tex", "@P+"),
    ('F="@P/old.tex"; cp a "$(dirname "$F")/main.tex"', "write", "@P/old.tex|@P/main.tex", ""),
    ('for f in "@P/old.tex" "@B/old.tex"; do cp draft.tex "$(dirname "$f")/"; done', "write",
     "draft.tex|@P/old.tex|@B/old.tex|@P/draft.tex|@B/draft.tex", ""),
    ('F="@P/old.tex"; cp a "${F%/*}/main.tex"', "write", "@P/old.tex|@P/main.tex", ""),
    # the variable is in sight, its new value is not
    ('F="@P/old.tex"; cp a "${F/old/main}"', "write", "@P/old.tex", "@P+"),
    ('F="@P/notes.txt"; pandoc "$F" -o "${F%.txt}.tex"', "write", "", "@P+"),
    ('F="@P/main.tex"; cat "${F%.tex}.log"', "read", "@P/main.tex", ""),
    ("bash -s \"@P\" <<'E'\ncp a \"$1/main.tex\"\nE", "write", "", "@P+"),
    ("bash -s -- \"@P/main.tex\" <<'E'\ncp a \"$1\"\nE", "write", "@P/main.tex", ""),
    # a default value
    ('D="${D:-@P}"; cp a "$D/main.tex"', "write", "@P/main.tex", "@P+"),
    ('D=${1:-@E}; cp a "$D/main.tex"', "write", "@P/main.tex", "@P+"),
    ("D=${D-'@P'}; cp a \"$D/main.tex\"", "write", "@P/main.tex", "@P+"),
    ('R="${R:-@P}"; D="${D:-$R/sections}"; cp a "$D/intro.tex"', "write", "@P/sections/intro.tex", "@P+|@P/sections+"),
    ('cp a "${D:-@P}/main.tex"', "write", "@P/main.tex", ""),
    (': "${D:=@P}"; cp a "$D/main.tex"', "write", "@P/main.tex", "@P+"),
    ('cd "${D:-@P}" && cp a main.tex', "write", "@P/main.tex", "@P+"),
    ('export D="${D:-@P}"; cp a "$D/main.tex"', "write", "@P/main.tex", "@P+"),
    ('cat "${D:-@P}/main.tex"', "read", "@P/main.tex", ""),
    # more than one folder
    ('for d in "@P" "@B"; do local e="$d"; cp a "$e/main.tex"; done', "write", "@P/main.tex|@B/main.tex", "@P+|@B+"),
    ('for d in "@P" "@B"; do (cd "$d" && sed -i s/a/b/ main.tex); done', "write",
     "@P/main.tex|@B/main.tex|main.tex", "@P+|@B+"),
    # variables that a script or a function reads
    ('P="@P"\npython3 - <<EOF\nopen("$P/main.tex", "w")\nEOF', "write", "@P/main.tex", "@P+"),
    ('export P="@P"; python3 make.py x.tex', "write", "", "@P+"),
    ("env P=\"@P\" sh -c 'cp a \"$P/main.tex\"'", "write", "@P/main.tex", "@P+"),
    ('f() { cp a "$1/main.tex"; }; f "@P"', "write", "", "@P+"),
    ("awk '{print > \"@P/main.tex\"}' a", "write", "@P/main.tex", ""),
    ("awk -f /dev/stdin a <<'E'\n{print > \"@P/main.tex\"}\nE", "write", "@P/main.tex", ""),
    ("cat > f.awk <<'E'\n{print > \"@P/main.tex\"}\nE\nawk -f f.awk a", "write", "@P/main.tex", ""),
    ("perl -e 'open(F, \">>@P/main.tex\"); print F 1'", "write", "@P/main.tex", ""),
    ("perl -e 'open F, \"> @P/main.tex\" or die; print F 1'", "write", "@P/main.tex", ""),
    ("perl -e 'open(F, \">@P/\" . \"$n.tex\"); print F 1'", "write", "", "@P+"),
    # a heredoc that becomes an argument or a variable
    ("python3 -c \"$(cat <<'E'\nopen('@P/main.tex', 'w')\nE\n)\"", "write", "@P/main.tex", ""),
    ("S=$(cat <<'E'\nopen('@P/main.tex', 'w')\nE\n)\npython3 -c \"$S\"", "write", "@P/main.tex", ""),
    ('P="@P"\nS=$(cat <<E\nopen("$P/main.tex", "w")\nE\n)\npython3 -c "$S"', "write", "@P/main.tex", "@P"),
    ("read -r -d '' S <<'E'\nopen('@P/main.tex', 'w')\nE\npython3 -c \"$S\"", "write", "@P/main.tex", ""),
    ("bash -c \"$(cat <<'E'\ncd '@P' && cat a > main.tex\nE\n)\"", "write", "@P/main.tex", "@P+"),
]

POWERSHELL_READS = r"""
Get-Content main.tex
Get-Content main.tex, refs.bib
Get-Content main.tex -TotalCount 50
Get-Content main.tex | Select-Object -First 50
gc main.tex | select -First 20
Get-Content main.tex | Where-Object { $_ -match 'cite' }
Get-Content main.tex | Out-String
Get-ChildItem *.tex | ForEach-Object { $_.Name }
Get-ChildItem *.tex | Select-Object Name, Length
Get-ChildItem -Recurse *.tex | Select-String 'foo'
[regex]::Matches((Get-Content main.tex -Raw), '\\cite').Count
foreach ($f in Get-ChildItem *.tex) { Get-Content $f }
if (Test-Path main.tex) { Get-Content main.tex }
$t = Get-Content main.tex -Raw; $t.Length
(Get-Item main.tex).Length
pdflatex main.tex | Out-Null
latexmk -pdf main.tex; if ($LASTEXITCODE -ne 0) { Get-Content main.log -Tail 30 }
& "C:\texlive\bin\pdflatex.exe" main.tex
Set-Location sections; Get-Content intro.tex
Write-Host "it's > main.tex"
$x = 5 # main.tex isn't changed
Get-ChildItem *.tex | ForEach-Object { Get-Content $_.FullName -TotalCount 3 }
New-Item -ItemType Directory build | Out-Null; pdflatex -output-directory=build main.tex
""".strip().split("\n")

POWERSHELL_WRITES = [
    ("Set-Content main.tex 'see old.tex'", "main.tex", ""),
    ("Set-Content -Path main.tex -Value $t", "main.tex", ""),
    ("Set-Content -LiteralPath 'main.tex' -Value 'x'", "main.tex", ""),
    ("Add-Content main.tex 'x'", "main.tex", "in-place"),
    ("'x' > main.tex", "main.tex", ""),
    ('"x" | Out-File -FilePath main.tex', "main.tex", ""),
    ('"x" | Out-File main.tex -Append', "main.tex", "in-place"),
    ("(Get-Content main.tex) -replace 'a','b' | Set-Content main.tex", "main.tex", ""),
    ("(gc main.tex -Raw).Replace('a','b') | Out-File main.tex -Encoding utf8", "main.tex", ""),
    ("$t = gc main.tex -Raw; $t = $t -replace 'a','b'; Set-Content main.tex $t", "main.tex", ""),
    ("@'\n\\input{old.tex} don't\n'@ | Set-Content main.tex", "main.tex", ""),
    ("$c = @\"\nit's \\input{old.tex}\n\"@\nSet-Content main.tex $c", "main.tex", ""),
    ("Get-ChildItem *.tex | ForEach-Object { (gc $_) -replace 'a','b' | sc $_ }", "main.tex|old.tex", "whole"),
    # `.FullName` is a property, not a file extension
    ("Get-ChildItem *.tex | ForEach-Object { Set-Content $_.FullName 'x' }", "main.tex|old.tex", "whole"),
    ("foreach ($f in Get-ChildItem *.tex) { 'x' | Out-File $f.FullName }", "main.tex|old.tex", "whole"),
    ("$f = Get-Item main.tex; 'x' > $f.FullName", "main.tex", "whole"),
    ("Set-Content (Get-Item main.tex).FullName 'x'", "main.tex", "whole"),
    ("$f = 'old.tex'; Set-Content $f.Replace('old','main') 'x'", "old.tex", "whole"),
    ("Copy-Item notes.txt -Destination:main.tex", "main.tex", ""),
    ("Set-Content -Force:$true main.tex 'x'", "main.tex", ""),
    ("[IO.File]::WriteAllText(\"main.tex\", $t)", "main.tex", "whole"),
    ("(Get-Item main.tex).Delete()", "main.tex", "whole"),
    ("Remove-Item old.tex", "old.tex", "in-place"),
    ("if (Test-Path old.tex) { Remove-Item old.tex }", "old.tex", "in-place"),
    ("Remove-Item -Path old.tex,main.tex", "old.tex|main.tex", "in-place"),
    ("Remove-Item -LiteralPath 'old.tex', 'main.tex' -Force", "old.tex|main.tex", "in-place"),
    ("Set-Content old.tex, main.tex 'x'", "old.tex|main.tex", ""),
    ("Add-Content -Path old.tex,main.tex -Value 'x'", "old.tex|main.tex", "in-place"),
    ("Copy-Item old.tex sections", "old.tex|sections/old.tex", ""),
    ("Move-Item -Path old.tex -Destination sections", "old.tex|sections/old.tex", ""),
    ("Rename-Item old.tex new.tex", "old.tex|new.tex", ""),
    ("Write-Host 'it''s'; Set-Content main.tex 'x'", "main.tex", ""),
    ("Write-Host \"a`\"b\"; Set-Content main.tex 'x'", "main.tex", ""),
    ("Set-Content `\n  main.tex 'x'", "main.tex", ""),
    ("$p = '@P'; Set-Content \"$p/main.tex\" 'x'", "main.tex", ""),
    ("Set-Location -Path sections; Set-Content intro.tex 'x'", "sections/intro.tex", ""),
    ("Push-Location sections; Set-Content intro.tex 'x'; Pop-Location", "sections/intro.tex", ""),
]


class PlanCase(unittest.TestCase):
    """A project "My Paper", one with brackets in its name, and a code folder."""
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        base = pathlib.Path(os.path.realpath(tmp.name))
        cls.paper, cls.draft, cls.out = base / "My Paper", base / "[ICML] Draft", base / "code"
        for folder in (cls.paper, cls.draft):
            for name in FILES:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text("text\n", encoding="utf-8")
        (cls.out / "build").mkdir(parents=True)
        for name in ("draft.tex", "build/tab.tex"):
            (cls.out / name).write_text("text\n", encoding="utf-8")

    def fill(self, text):
        for mark, folder in (("@P", self.paper), ("@B", self.draft), ("@O", self.out), ("@T", self.out.parent)):
            text = text.replace(mark, folder.as_posix())
        return text.replace("@E", self.paper.as_posix().replace(" ", "\\ "))

    def payload(self, command, cwd=None, tool="Bash"):
        return {"tool_name": tool, "cwd": str(cwd or self.paper), "tool_input": {"command": self.fill(command)}}

    def plan(self, command, cwd=None, tool="Bash"):
        return hook_targets._hook_plan(self.payload(command, cwd, tool))

    def paths(self, names, cwd=None):
        return {(cwd or self.paper) / self.fill(n) for n in names.split("|") if n}

    def assert_write(self, command, names, flags, tool="Bash"):
        plan = self.plan(command, tool=tool)
        got = " ".join(["whole"] * plan.whole + ["in-place"] * plan.in_place)
        self.assertEqual((plan.kind, set(plan.paths), got), ("write", self.paths(names), flags))


class CommandTableTests(PlanCase):
    def test_reads(self):
        for command in READS:
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((plan.kind, plan.whole, plan.in_place), ("read", False, False))
                self.assertEqual(plan.cwd, self.paper)

    def test_writes(self):
        for command, names, flags in WRITES:
            with self.subTest(command=command):
                self.assert_write(command, names, flags)
        self.assertEqual(self.plan("pandoc notes.txt -Nsomain.tex").written, (self.paper / "main.tex",))

    def test_from_another_folder(self):
        for command, kind, names, folders in OUTSIDE:
            with self.subTest(command=command):
                plan = self.plan(command, cwd=self.out)
                self.assertEqual((plan.kind, set(plan.paths)), (kind, self.paths(names, self.out)))
                self.assertEqual(dict(plan.folders), {
                    pathlib.Path(self.fill(f.rstrip("+"))): f.endswith("+") for f in folders.split("|") if f})

    def test_powershell_reads(self):
        for command in POWERSHELL_READS:
            with self.subTest(command=command):
                self.assertEqual(self.plan(command, tool="PowerShell").kind, "read")

    def test_powershell_writes(self):
        for command, names, flags in POWERSHELL_WRITES:
            with self.subTest(command=command):
                self.assert_write(command, names, flags, tool="PowerShell")

    def test_powershell_scripts_that_name_the_project_from_another_folder(self):
        for command in ("%s | python -", "%s | python", "%s | node -", "$code = %s\n$code | python -",
                        "%s | Set-Content fix.py\npython fix.py", "Set-Content -Path fix.py -Value %s\npython fix.py",
                        "%s | Out-File -Encoding utf8 fix.py; python fix.py", "%s > fix.py; python fix.py"):
            for text in ("@'\np = '@P/main.tex'\nopen(p,'w').write('x')\n'@", "\"open('@P/main.tex','w')\""):
                with self.subTest(command=command, text=text):
                    plan = self.plan(command % text, self.out, "PowerShell")
                    self.assertEqual((plan.kind, plan.written), ("write", (self.paper / "main.tex",)))

    def test_a_loop_in_several_folders(self):
        plan = self.plan("for d in . sections; do (cd $d; for f in *.tex; do cp a $f; done); done")
        self.assertLessEqual(self.paths("main.tex|old.tex|sections/intro.tex|sections/methods.tex"), set(plan.paths))
        plan = self.plan('for d in "@P" "@B" $MORE_FOLDERS; do (cd "$d" && cp a main.tex); done', self.out)
        self.assertEqual((plan.whole, dict(plan.folders)), (True, {self.paper: True, self.draft: True}))

    def test_every_round_of_a_loop_has_its_own_target(self):
        both = "main.tex|old.tex"
        for command, names in (
                ("for f in main.tex old.tex; do cp a $f; done", both),
                ("for f in *.tex; do sed s/a/b/ \"$f\" > /tmp/t && mv /tmp/t \"$f\"; done", both),
                ("for f in main old; do install -m 644 a \"$f.tex\"; done", both),
                ("for f in main.tex old.tex; do cmp -s a $f || rsync -a a $f; done", both),
                ("for f in main.tex old.tex; do sort a -o $f; done", both),
                ("for f in main.tex old.tex; do pandoc a -o $f; done", both),
                ("for f in main.tex old.tex; do bash -c \"cp a $f\"; done", both),
                ("for f in main.tex old.tex; do find . -name $f -delete; done", both),
                ("for f in main.tex old.tex; do cp $f sections/$f; done", "sections/main.tex|sections/old.tex"),
                ("for d in . sections; do cp old.tex $d/; done", "old.tex|sections/old.tex"),
                ("for d in . sections; do git -C $d checkout -- main.tex; done", "main.tex|sections/main.tex"),
                ("for d in . sections; do for f in main old; do cp a $d/$f.tex; done; done",
                 both + "|sections/main.tex|sections/old.tex"),
                ("files=(main.tex old.tex); cp \"${files[@]}\" sections/", "sections/main.tex|sections/old.tex"),
                ("files=(main.tex old.tex); for f in \"${files[@]}\"; do cp a $f; done", both),
                ("F=main.tex; [ -f $F ] || F=old.tex; cp a $F", both),
                ("RUN=echo; [ -z \"$DRY\" ] && RUN=; $RUN cp a main.tex", "main.tex"),
                ("cat > /tmp/d.sh <<'E'\nfor f in main.tex old.tex; do cp a $f; done\nE\nbash /tmp/d.sh", both)):
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((set(plan.written), plan.whole), (self.paths(names), False))
        plan = self.plan('for d in "@P" "@B"; do cp draft.tex "$d/"; done', self.out)
        self.assertEqual((set(plan.written), plan.whole), (self.paths("@P/draft.tex|@B/draft.tex"), False))

    def test_a_program_that_gets_a_file_and_a_folder(self):
        # (command, what it writes in the project, may it write other files there?)
        for command, names, whole in (
                ('ln -sf "@O/draft.tex" "@P/"', "@P/draft.tex", False),
                ('cd "@P" && ln -sf /nowhere/refs.bib', "@P/refs.bib", True),
                ('cd "@P" && ln -sf "@B/refs.bib" .', "@P/refs.bib", False),
                ('scp host:/tmp/main.tex "@P/"', "@P/main.tex", False),
                ('cd "@P" && scp host:out/intro.tex sections/', "@P/sections/intro.tex", False),
                ("scp 'host:out/*.tex' \"@P/sections/\"", "", True),
                ("rsync -av 'host:out/*.tex' \"@P/sections/\"", "", True),
                ('scp -r host:out "@P/sections"; ls "@P"/*.tex', "", True),
                ('docker cp box:/tmp/main.tex "@P/"', "@P/main.tex", False),
                ('ditto build "@P"; ls "@P"/*.tex', "@P/tab.tex", False),
                ('make; ditto build "@P"; ls "@P"/*.tex', "", True),
                ('gcp draft.tex "@P/"', "@P/draft.tex", False),
                ('rclone copyto remote:out/main.tex "@P"', "@P/main.tex", True),
                ('python3 export.py build/tab.tex "@P"', "@P/tab.tex", True),
                ('python3 -c "import sys; copy(sys.argv[1], sys.argv[2])" build/tab.tex "@P"', "@P/tab.tex", True),
                ('docker run -v "@P:/w" pandoc notes.txt -o main.tex', "@P/main.tex", False),
                ('docker run --volume="@P":/w pandoc notes.txt -o main.tex', "@P/main.tex", False),
                ('cd "@P" && python3 split.py main.tex sections/', "@P/main.tex", True)):
            with self.subTest(command=command):
                plan = self.plan(command, self.out)
                self.assertEqual((plan.kind, plan.whole), ("write", whole))
                self.assertLessEqual(self.paths(names), set(plan.written))
                if whole:
                    self.assertTrue(any(w and self.paper in (p, *p.parents) for p, w in plan.folders))
        # The file lies in the folder, or no LaTeX file does.
        (self.out / "empty").mkdir(exist_ok=True)
        for command in ("python3 lint.py main.tex .", "python3 lint.py sections/intro.tex sections",
                        'python3 lint.py main.tex "@P"', 'python3 build.py main.tex "@O/empty"'):
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((plan.whole, [p for p in plan.written if p.exists()]),
                                 (False, [plan.written[0]]))
        for command in ('scp "@P/main.tex" me@host:paper/', 'rsync -av "@P/" "$HOST:paper/"; ls "@P"/*.tex',
                        'docker cp "@P/main.tex" box:/tmp/'):
            self.assertEqual(self.plan(command, self.out).kind, "read", command)

    def test_a_variable_that_counts_has_no_fixed_value(self):
        for command in ("i=1; for f in a b; do cp a s$i.tex; ((i++)); done",
                        "i=1; while [ $i -le 3 ]; do cp a s$i.tex; (( i += 1 )); done",
                        "i=0; until [ $((++i)) -gt 2 ]; do cp a s$i.tex; done",
                        "i=1; : $((i++)); cp a s$i.tex",
                        "i=1; while [ $i -le 3 ]; do cp a s$i.tex; let i++; done",
                        "n=1; printf -v n '%02d' 3; cp a s$n.tex",
                        "f=s1.tex; while true; do cp a $f; read -r f || break; done < names"):
            self.assertTrue(self.plan(command).whole, command)
        self.assertTrue(self.plan("$i = 1; foreach ($f in 1,2) { cp a \"s$i.tex\"; $i++ }", tool="PowerShell").whole)
        plan = self.plan("n=0; for f in a b; do ((n++)); cp $f main.tex; done")
        self.assertEqual((plan.paths, plan.whole), ([self.paper / "main.tex"], False))
        plan = self.plan("n=0; for f in *.tex; do ((n+=1)); wc -l $f; done; if (( n <= 3 )); then cat main.tex; fi")
        self.assertEqual(plan.kind, "read")

    def test_a_command_with_too_many_words(self):
        for command in ("find . " + "-name x.aux -o " * 1000 + "-delete", "git " + "-C . " * 1500 + "checkout .",
                        "sed " + "-e s/a/b/ " * 1500 + "-i main.tex"):
            self.assertTrue(self.plan(command + "; ls main.tex").whole, command[:20])
        self.assertEqual(self.plan("grep foo " + "main.tex " * 3000).kind, "read")

    def test_names_in_lists_and_tables(self):
        both, one = "@P/main.tex|@P/old.tex", "@P/main.tex"
        for command, names in (
                ('declare -A M; M[a]="@P/main.tex"; cp a "${M[a]}"', one),
                ('declare -A M; M["a"]="@P/main.tex"; cp a "${M["a"]}"', one),
                ('A[0]="@P/main.tex"; A[1]="@P/old.tex"; for i in 0 1; do cp a "${A[$i]}"; done', both),
                ('declare -a A=("@P/main.tex" "@P/old.tex"); for f in "${A[@]}"; do cp a "$f"; done', both),
                ('declare -A M=([a]="@P/main.tex" [b]="@P/old.tex"); for k in a b; do cp a "${M[$k]}"; done', both),
                ("while IFS=, read -r s d; do cp \"$s\" \"$d\"; done <<'E'\na,@P/main.tex\nb,@P/old.tex\nE", both),
                ("while IFS=$'\\t' read -r s d; do cp \"$s\" \"$d\"; done <<'E'\na\t@P/main.tex\nE", one),
                ("cat > l.txt <<'E'\n@P/main.tex\nE\nxargs -I{} cp a {} < l.txt", one),
                ("xargs -I{} cp a {} <<'E'\n@P/main.tex\nE", one),
                ("F=$(cat <<'E'\n@P/main.tex\nE\n); cp a \"$F\"", one),
                # zsh
                ('for f ("@P/main.tex" "@P/old.tex") cp a $f', both),
                ('for f ("@P/main.tex" "@P/old.tex"); do cp a $f; done', both),
                ("cd \"@P\" && echo x >!main.tex", one)):
            with self.subTest(command=command):
                plan = self.plan(command, self.out)
                got = set(plan.written) | (set(plan.paths) if plan.whole and plan.anywhere else set())
                self.assertLessEqual(self.paths(names), got)
        self.assertEqual(self.plan("for f (*.tex) wc -l $f").kind, "read")

    def test_a_note_about_a_file_does_not_hide_what_a_script_may_write(self):
        note = "cat > notes.md <<'E'\nsee main.tex\nE\n"
        for command in ("python3 fix.py --ext=.tex", "make", "python3 fix.py notes.md", "python3 -m notes"):
            self.assertTrue(self.plan(note + command).whole, command)
        self.assertEqual(self.plan(note + "sed -i s/a/b/ old.tex").paths, [self.paper / "old.tex"])

    def test_code_that_starts_at_the_home_folder(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.out.parent), "USERPROFILE": str(self.out.parent)}):
            for code in ("p = Path.home() / 'My Paper/main.tex'", "p = Path.home() / 'My Paper' / 'main.tex'",
                         "d = Path.home() / 'My Paper' / 'sections/..'\np = d / 'main.tex'",
                         "p = Path.home().joinpath('My Paper', 'main.tex')",
                         "p = os.path.join(os.environ['HOME'], 'My Paper/sections/..', 'main.tex')",
                         "p = f\"{os.environ['HOME']}/My Paper/main.tex\"", "p = f'{home()}/My Paper/main.tex'",
                         "p = os.path.expanduser('~') + '/My Paper/main.tex'",
                         "p = \"$ENV{HOME}/My Paper/main.tex\"", "p = os.path.expanduser('~/My Paper/main.tex')",
                         # right next to another text
                         "open(os.environ[\"HOME\"] + \"/My Paper/main.tex\", \"w\")",
                         "open(F, \">>\", \"$ENV{HOME}/My Paper/main.tex\")", "open(F, \">>$ENV{HOME}/My Paper/main.tex\")"):
                with self.subTest(code=code):
                    plan = self.plan(f"python3 - <<'E'\n{code}\nopen(p, 'w').write('x')\nE", self.out)
                    self.assertIn(cli._path_key(self.paper / "main.tex"), map(cli._path_key, plan.written))
        # Without the home folder a name is looked up in the current one.
        plan = self.plan("python3 -c \"open('My Paper/main.tex', 'w')\"", self.out)
        self.assertEqual(plan.written, ())

    def test_code_that_puts_a_path_together(self):
        # Run in the project @B, which has files of the same names.
        both = 'copy(join("sections", "intro.tex"), join(P, "sections", "intro.tex"))'
        with mock.patch.dict(os.environ, {"HOME": str(self.out.parent), "USERPROFILE": str(self.out.parent)}):
            for code, whole in (
                    (f'P = "@P"\n{both}', False),
                    ('P = Path("@P") / "sections"\nfor n in ["intro.tex"]: copy(Path("sections") / n, P / n)', False),
                    ('P = "@P/"\nopen(P + "sections/" + "intro.tex", "w")', False),
                    ('P = "@P"\nopen(P + "/sections/intro.tex", "w")', False),
                    ('P = "@P"\nopen("{}/{}/{}".format(P, "sections", "intro.tex"), "w")', False),
                    ('P = "@P"\nopen("%s/sections/%s" % (P, "intro.tex"), "w")', True),
                    ('T = Path("@T")\nfor p in ("My Paper",): (T / p / "sections" / "intro.tex").write_text("x")', False),
                    ('P = Path.home() / "My Paper"\n(P / "sections" / "intro.tex").write_text("x")', False),
                    ('P = Path.cwd().parent / "My Paper"\n(P / "sections" / "intro.tex").write_text("x")', False),
                    ('import os; os.system("cp sections/intro.tex \'@P/sections/\'")', False),
                    ('import shutil; shutil.copy("@B/sections/intro.tex", "@P/sections")', False),
                    ('import shutil; shutil.copy("@B/sections/intro.tex", join("@P", argv[1]))', False)):
                with self.subTest(code=code):
                    plan = self.plan(f"python3 - <<'E'\n{code}\nE", self.draft)
                    self.assertEqual(plan.whole, whole)
                    if whole:
                        self.assertIn((self.paper, True), plan.folders)
                    else:
                        self.assertIn(self.paper / "sections/intro.tex", plan.written)
                        self.assertNotIn(self.paper / "main.tex", plan.written)
            plan = self.plan("python3 -c 'import shutil; shutil.copy(\"@O/draft.tex\", \"@P\")'", self.draft)
            self.assertEqual((set(plan.written), plan.whole), (self.paths("@O/draft.tex|@P/draft.tex"), False))
            for start in ('export P="@P"; python3 -', 'python3 - "@P"'):
                plan = self.plan(f"{start} <<'E'\nP = where()\n{both}\nE", self.draft)
                self.assertIn(self.paper / "sections/intro.tex", plan.written)
        plan = self.plan("python3 - <<'E'\nP = Path('sections')\n(P / 'intro.tex').write_text('x')\nE")
        self.assertEqual((plan.written, plan.whole), ((self.paper / "sections/intro.tex",), False))

    def test_code_that_reads_from_another_folder(self):
        # It writes one file of the project, whatever else it finds elsewhere.
        (self.out / "empty").mkdir(exist_ok=True)
        full, joined = 'open("@P/sections/intro.tex", "w")', 'O = "@P/sections"\nopen(join(O, "intro.tex"), "w")'
        relative = 'open("sections/intro.tex", "w")'
        for data, code, cwd in (("@O/empty", full, None), ("@O", full, None), ("@O", full, self.draft),
                                ("@O/empty", joined, self.draft), ("@O", joined, self.draft),
                                ("@O", relative, None), ("~", relative, None), ("/", relative, None)):
            with self.subTest(data=data, code=code, cwd=cwd):
                plan = self.plan(f"python3 - <<'E'\nD = '{data}'\nx = read(join(D, 'x.csv'))\n{code}\nE", cwd)
                self.assertEqual([p for p in plan.written if p.exists() and self.paper in p.parents],
                                 [self.paper / "sections/intro.tex"])
                places = [cwd or self.paper] * plan.here + [p for p, may_write in plan.folders if may_write]
                self.assertFalse(plan.whole and any(self.paper in (p, *p.parents) for p in places))

    def test_code_that_writes_into_a_folder_without_naming_the_file(self):
        # It also names main.tex, which says nothing about the other files.
        edit = "\ns = open('main.tex').read()\nopen('main.tex', 'w').write(s + 'x')"
        new = self.out / "new"
        new.mkdir()
        self.addCleanup(shutil.rmtree, new)
        for name in ("intro.tex", "added.tex"):
            (new / name).write_text("x")
        copies = ("shutil.copytree('@O/new', 'sections', dirs_exist_ok=True)",
                  "shutil.copytree('@O/new', join('@P', 'sections'), dirs_exist_ok=True)",
                  "R = '@P'; shutil.copytree('@O/new', f'{R}/sections', dirs_exist_ok=True)",
                  "R = '@P'; shutil.copytree('@O/new', R + '/sections', dirs_exist_ok=True)",
                  "S, R = '@O/new', '@P'; os.system(f'cp -r {S}/. {R}/sections/')",
                  "subprocess.run(['cp', '-R', '@O/new/', 'sections/'])",
                  "os.system('cp -R @O/new/. sections/')",
                  "os.system('rm -r sections; mv @O/new sections')",
                  "shutil.rmtree('sections'); shutil.move('@O/new', 'sections')")
        names = ("for n in json.load(f): open('sections/' + n, 'w').write('x')",
                 "for n in names: (Path('sections') / n).write_text('x')",
                 "R = '@P'\nfor n in names: open(f'{R}/sections/{n}', 'w').write('x')",
                 "for n in f.read().split(): shutil.copy('@O/new/' + n, 'sections')")
        for code in copies + names:
            with self.subTest(code=code):
                plan = self.plan(f"python3 - <<'E'\n{code}{edit}\nE")
                self.assertIn(self.paper / "sections/intro.tex", plan.written)
                self.assertIn(self.paper / "main.tex", plan.written)
                self.assertFalse(plan.whole)
                self.assertNotIn(self.paper / "refs.bib", plan.written)
        # A file that the copy adds may be on Overleaf already.
        self.assertIn(self.paper / "sections/added.tex", self.plan(f"python3 -c \"{copies[0]}{edit}\"").written)
        # The names in main.tex can be any file of the project.
        plan = self.plan("python3 - <<'E'\nfor n in re.findall(r'\\\\input\\{(.*?)\\}', s):\n"
                         f"    open(n + '.tex', 'w').write('x'){edit}\nE")
        self.assertTrue(plan.whole)

    def test_code_that_names_a_folder_but_no_latex_file_may_write_any(self):
        # The folder says only where some of the files go.
        node = "for (const n of names) fs.copyFileSync(`${s}/${n}.tex`, `sections/${n}.tex`); const s = '@O'"
        for command in ("python3 - <<'E'\nmkdir('sections')\nfor n in json.load(f): open(n, 'w')\nE\nlatexmk main.tex",
                        "python3 - <<'E'\nS = '@O'\nshutil.copytree(S, f'{R}/x')\nE\nlatexmk main.tex",
                        f"node - <<'E'\n{node}\nE", f"node - <<'E'\n{node}; edit('main.tex')\nE"):
            with self.subTest(command=command):
                self.assertTrue(self.plan(command).whole)

    def test_a_file_copied_by_name_is_named_even_if_the_script_may_write_others(self):
        # Files that a call names are also checked for edits that were pulled earlier.
        for more in ("have = re.findall(r'\\\\input\\{(.*?)\\}', s)", "log(`wrote ${n}.tex`)"):
            for folder in ("'sections'", "join('@P', 'sections')", "Path('@P') / 'sections'"):
                with self.subTest(more=more, folder=folder):
                    plan = self.plan(f"python3 - <<'E'\nshutil.copy('@B/sections/intro.tex', {folder})\n"
                                     f"s = open('main.tex').read()\n{more}\nopen('main.tex', 'w').write(s)\nE")
                    self.assertTrue(plan.whole)
                    self.assertIn(self.paper / "sections/intro.tex", plan.written)

    def test_a_folder_in_a_shell_string_does_not_say_where_other_names_are(self):
        # ./intro.tex is not there yet, so the other names may be anything, too.
        plan = self.plan("python3 - <<'E'\nos.system('cp -r @O/. sections/')\nopen('intro.tex', 'w')\n"
                         "for n in json.load(f): open(n, 'w')\nE")
        self.assertTrue(plan.whole)

    def test_a_folder_with_too_many_files_to_list(self):
        many = self.paper / "many"
        many.mkdir()
        self.addCleanup(shutil.rmtree, many)
        for i in range(hook_targets._MAX_MATCHES + 1):
            (many / f"t{i}.tex").write_text("x")
        plan = self.plan("python3 - <<'E'\nshutil.copytree('@O/build', '@P/many')\nopen('@P/main.tex', 'a')\nE", self.out)
        self.assertTrue(plan.whole and dict(plan.folders)[many])

    def test_code_does_not_look_through_the_home_folder(self):
        with mock.patch.dict(os.environ, HOME=str(self.out.parent), USERPROFILE=str(self.out.parent)), \
                mock.patch.object(hook_targets.os, "walk", side_effect=os.walk) as walk:
            for name in ("~", "/"):
                self.plan(f"python3 - <<'E'\nh = expanduser('{name}')\nshutil.copytree(h + 'x', 'sections')\n"
                          "open('main.tex', 'a')\nE")
        walked = {pathlib.Path(call.args[0]) for call in walk.call_args_list}
        self.assertTrue(walked)
        self.assertFalse(walked & {self.out.parent, *self.out.parent.parents})

    def test_code_that_copies_no_latex_file_or_inserts_an_input_line(self):
        for name in ("figures", "plots"):
            (self.paper / name).mkdir()
            self.addCleanup(shutil.rmtree, self.paper / name)
            (self.paper / name / "a.pdf").write_text("x")
        for code in ("shutil.copytree('plots', 'figures', dirs_exist_ok=True)", "shutil.copy('@O/a.pdf', 'figures')",
                     "s = s.replace('A', r'\\input{sections/intro}')", "os.makedirs('figures', exist_ok=True)",
                     "s = re.sub(r'\\\\input\\{sections/old\\}', '', s)",
                     "print(re.findall(r'\\\\input\\{(.*?)\\}', s))",
                     "for f in re.findall(r'\\\\includegraphics\\{(.*?)\\}', s): check(f)",
                     "os.makedirs(f'{R}/sections', exist_ok=True)"):
            with self.subTest(code=code):
                plan = self.plan(f"python3 - <<'E'\n{code}\nopen('main.tex', 'w').write(s)\nE")
                self.assertEqual([p for p in plan.written if p.exists()], [self.paper / "main.tex"])
                self.assertFalse(plan.whole)

    def test_a_script_that_puts_its_argument_into_a_folder(self):
        for code in ("t = join('@P', sys.argv[1])", "os.chdir('@P'); t = sys.argv[1]"):
            with self.subTest(code=code):
                plan = self.plan(f"python3 - main.tex <<'E'\n{code}\nopen(t, 'w').write('x')\nE", self.draft)
                self.assertIn(self.paper / "main.tex", plan.written)

    def test_code_that_copies_into_a_folder_of_the_project_it_runs_in(self):
        for source, folder, name in (("@O/draft.tex", ".", "draft.tex"), ("@O/draft.tex", "@P", "draft.tex"),
                                     ("@O/draft.tex", "sections", "sections/draft.tex"),
                                     ("@B/sections/intro.tex", "@P/sections/", "sections/intro.tex")):
            with self.subTest(source=source, folder=folder):
                plan = self.plan(f"python3 -c \"import shutil; shutil.copy('{source}', '{folder}')\"")
                self.assertIn(self.paper / name, plan.written)
                self.assertFalse(plan.whole)

    def test_a_script_that_starts_itself(self):
        for start in ("./a.sh", "bash a.sh"):
            plan = self.plan("cat > a.sh <<'E'\n" + f"{start}\n" * 50 + f"cp a main.tex\nE\n{start}")
            self.assertEqual((plan.whole, plan.written), (True, (self.paper / "main.tex",)))

    def test_a_loop_with_too_many_rounds(self):
        many = " ".join(map(str, range(9)))
        plan = self.plan(f"for a in {many}; do for b in {many}; do cp $a.txt $b.tex; done; done")
        self.assertTrue(plan.whole)
        with mock.patch.object(hook_targets, "_MAX_TURNS", 1):
            self.assertTrue(self.plan("for f in main.tex old.tex; do cp a $f; done").whole)

    def test_a_wildcard_in_a_folder_with_brackets(self):
        for tool in ("Bash", "PowerShell"):
            plan = self.plan('cat "@B"/*.tex' if tool == "Bash" else 'Get-Content "@B/*.tex"', self.out, tool)
            self.assertEqual(set(plan.paths), self.paths("@B/main.tex|@B/old.tex"))

    def test_past_a_limit_a_write_counts_as_unknown(self):
        for limit, value, command in (
                ("_MAX_MATCHES", 1, "sed -i s/a/b/ *.tex"), ("_MAX_GLOBS", 0, "sed -i s/a/b/ *.tex"),
                ("_MAX_MATCHED", 5, "cp sections/*.tex .; " * 9),
                ("_MAX_STATS", 3, "sed -i s/a/b/ 1 2 3 4 main.tex"), ("_MAX_WORDS", 2, "tee {a,b,main}.tex"),
                ("_MAX_NESTING", 1, "bash -c \"bash -c 'cp a main.tex'\""), ("_MAX_DEPTH", 1, "(((cp a main.tex)))"),
                ("_MAX_DIRS", 1, "if cd sections; then cp a main.tex; fi")):
            with self.subTest(limit=limit):
                self.assertFalse(self.plan(command).whole)
                with mock.patch.object(hook_targets, limit, value):
                    plan = self.plan(command)
                self.assertEqual((plan.kind, plan.whole), ("write", True))

    def test_the_tables_are_large_enough(self):
        self.assertGreater(len(READS) + len(WRITES) + len(OUTSIDE), 220)

    def test_a_long_message_is_not_a_file_name(self):
        text = "Rewrite the introduction and the summary of the results " * 6 + "in main.tex"
        self.assertEqual(self.plan(f'git commit -m "{text}"')[:2], ("read", []))
        self.assertEqual(self.plan(f'python3 -c "{text}"').paths, [self.paper / "main.tex"])

    def test_no_such_user(self):
        for command in ("cat ~nosuchuser0/main.tex", "cd ~nosuchuser0 && sed -i x main.tex"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.plan(command).kind)
        body = "cat > main.tex <<'EOF'\nsee~\\input{t1.tex} and ~nosuchuser0/a.tex\nEOF"
        self.assertEqual(self.plan(body)[:2], ("write", [self.paper / "main.tex"]))

    def test_a_parser_bug_does_not_let_a_write_through(self):
        with mock.patch.object(hook_targets, "_parse", side_effect=RuntimeError):
            plan = self.plan("cp a main.tex")
            self.assertEqual((plan.kind, plan.whole, plan.cwd), ("write", True, self.paper))
            self.assertIsNone(self.plan("cat notes.txt").kind)
            # The project is guarded also when the command runs in another folder.
            plan = self.plan('cp a "@P/main.tex"; cp b "@B/"', self.out)
            self.assertTrue(plan.whole)
            self.assertIn(self.paper / "main.tex", plan.paths)
            self.assertIn((self.draft, True), plan.folders)
            self.assertEqual(cli._pure_delete_targets(self.payload("rm old.tex")), set())

    def test_find_in_a_folder_that_only_the_shell_knows(self):
        for name in ("*.tex", "old.tex"):
            plan = self.plan(f'find "$ROOT/build" -name "{name}" -delete; cp draft.tex "@P/"', self.out)
            self.assertEqual((plan.whole, plan.written), (True, (self.paper / "draft.tex",)))

    def test_a_plan_starts_with_kind_paths_and_folder(self):
        self.assertEqual(self.plan("sed -i s/a/b/ main.tex")[:3], ("write", [self.paper / "main.tex"], self.paper))


class NoMentionTests(PlanCase):
    """Commands without a LaTeX extension: searches and compiles are reads."""
    def test_searches_and_compiles_refresh(self):
        for command in ("rg theorem", "grep -rn 'Assumption 2' .", "grep -R foo sections", "ag foo", "ack foo",
                        "git grep foo", "cat sections/*", "head -5 sections/*", "tail -n 3 sections/*",
                        "latexmk -pdf main", "latexmk", "pdflatex main", "xelatex main", "lualatex main",
                        "tectonic main", "cd sections && rg foo", "rg -l foo | xargs grep bar",
                        "timeout 60 latexmk -pdf main 2>&1 | tail"):
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((plan.kind, plan.cwd, plan.whole), ("read", self.paper, False))

    def test_a_pattern_for_latex_files_is_a_mention(self):
        edit = "xargs sed -i s/a/b/"
        for command in (f"find . -type f | grep -E '\\.(tex|bib)$' | {edit}", f"ls | grep '\\.\\(bib\\|tex\\)$' | {edit}",
                        f"ls | grep '[.]tex$' | {edit}", f"grep -rl foo --include='*.'{{bib,tex}} . | {edit}",
                        "find -E . -regex '.*\\.(sty|tex)' -exec sed -i s/a/b/ {} +",
                        "find . -regex '.*\\.\\(tex\\|bib\\)' -exec sed -i s/a/b/ {} +",
                        "shopt -s extglob; sed -i s/a/b/ *.@(bib|tex)",
                        f"rg -l foo -t tex | {edit}", f"rg -l foo --type=tex | {edit}", f"rg -lttex foo . | {edit}",
                        f"fd -e tex | {edit}", "fd . sections --extension bib -x sed -i s/a/b/",
                        "python3 - <<'E'\nfor f in files:\n    if re.search(r'\\.(?:bib|tex)$', f): fix(f)\nE"):
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((plan.kind, plan.whole, plan.cwd), ("write", True, self.paper))
        for command in ("grep -E '\\.(log|aux)$' notes.txt | xargs rm", "tar -t texts.tar", "echo '(tex|bib)' > notes.txt",
                        "grep -e tex notes.txt"):
            with self.subTest(command=command):
                self.assertIsNone(self.plan(command).kind)

    def test_the_rest_is_not_ours(self):
        for command in ("ls", "git status", "git commit -am x", "python3 fix.py", "cat notes.txt", "ls | grep foo",
                        "ps aux | rg latex", "echo latexmk", "grep foo notes.txt", "rm -rf build", ""):
            with self.subTest(command=command):
                self.assertEqual(cli._hook_plan(self.payload(command))[:3], (None, [], None))


class NoNameTests(unittest.TestCase):
    """Commands that change LaTeX files without naming one, run in the project
    (P) or in the folder with the code next to it (C)."""
    FILES = {
        "P/main.tex": "Text.", "P/sections/intro.tex": "intro", "P/refs.bib": "", "P/tables/t1.tex": "1", "P/notes.md": "n",
        "P/figures/a.pdf": "x", "P/build/x.aux": "x",
        "P/Makefile": "MAIN = main\nall: pdf\n\npdf: tables $(MAIN).pdf\n\n%.pdf: %.tex\n\tlatexmk -pdf $<\n\n"
                      "tables:\n\t@cp ../C/out/*.tex $@/\n\nclean:\n\trm -f *.aux *.log\n\n"
                      "deep:\n\t$(MAKE) tables\n\nstyle:\n\tfor f in sections/*; do \\\n\t  sed -i s/a/b/ $$f; done\n",
        "P/fix.py": "s = open('main.tex').read()\nopen('main.tex', 'w').write(s.upper())\n",
        "P/words.py": "import re, sys\ntext = open('main.tex').read()\nprint(len(re.findall(r'\\w+', text)))\n",
        "P/hello.py": "print('hello')\n",
        "P/build.sh": "#!/bin/bash\nset -e\nnpm test\nlatexmk -pdf main.tex\nbibtex main\n",
        "P/sub.sh": "#!/bin/bash\nfor f in sections/*.tex; do\n  sed -i 's/a/b/' \"$f\"\ndone\n",
        "C/config.py": "from pathlib import Path\nPAPER = Path('@/P')\n",
        "C/export.py": "import pandas as pd\nfrom config import PAPER\ndf.to_latex(PAPER / 'tables' / 't1.tex')\n",
        "C/loop.py": "for n in names:\n    open(f'@/P/tables/{n}.tex', 'w').write('x')\n",
        "C/scripts/up.py": "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n"
                           "(ROOT / 'P' / 'main.tex').write_text('x')\n",
        "C/train.py": "import torch\ntorch.save({}, 'model.pt')\n",
        "C/an.do": 'global tab "@/P/tables"\nesttab using "$tab/t1.tex", replace\n', "C/master.do": "do an\n",
        "C/paths.R": 'paper <- "@/P"\n', "C/an.R": 'source("paths.R")\nstargazer(m, out = file.path(paper, "tables", "t1.tex"))\n',
        "C/deploy.sh": "#!/bin/bash\npython3 export.py\nrsync -a out/ @/P/tables/\n",
        "C/gen.sh": "#!/bin/bash\npython3 export.py\n", "C/run.sh": "#!/bin/bash\nnpm test\necho done\n",
        "C/env.sh": "OUT=@/P/tables\n", "C/out/t1.tex": "new", "C/out/fig.pdf": "x", "C/figs/f.pdf": "x",
        "C/pkg/__init__.py": "", "C/pkg/mk.py": "open('@/P/tables/t1.tex', 'w')\n", "C/test_x.py": "def test(): pass\n",
        "C/nb.ipynb": '{"cells": [{"cell_type": "code", "source": ["open(\'@/P/main.tex\', \'w\')\\n"], "outputs": []}]}',
        "C/bad.ipynb": "{", "C/tool": "\0\1main.tex",
    }
    ALL = "all of the project"
    IN_THE_PROJECT = (
        ("python3 fix.py", "main.tex"), ("python fix.py --dry", "main.tex"), ("python3 -m fix", "main.tex"),
        ("uv run fix.py", "main.tex"), ("python3 < fix.py", "main.tex"), ("cat fix.py | python3 -", "main.tex"),
        ("python3 -c 'import fix'", "main.tex"), ("./sub.sh", "sections/intro.tex"), ("bash -e sub.sh", "sections/intro.tex"),
        ("cat sub.sh | bash", "sections/intro.tex"), ("source sub.sh", "sections/intro.tex"),
        ("make", "tables/t1.tex"), ("make pdf", "tables/t1.tex"), ("make -j 4 deep", "tables/t1.tex"),
        ("make style", "sections/intro.tex"), ("git pull", ALL), ("git stash pop", ALL), ("git checkout .", ALL),
        ("git reset --hard HEAD~1", ALL), ("sed -i 's/a/b/g' *", "main.tex|refs.bib"),
        ("perl -pi -e 's/a/b/' sections/*", "sections/intro.tex"), ("grep -rl foo . | xargs sed -i s/foo/bar/", ALL),
        ("find . -type f -exec sed -i s/a/b/ {} +", ALL), ("cp -r ../C/out/ tables/", "tables/t1.tex|tables/out/t1.tex"),
        ("cp -r ../C/out/* tables/", "tables/t1.tex"), ("rsync -a ../C/out/ tables/", "tables/t1.tex|tables/out/t1.tex"),
        ("python3 x.py; cp -r ../C/out/ tables/", ALL), ("rsync -a --delete ../C/out/ tables/", ALL),
        ("cp -r a ../C/out; cp -r ../C/out/ tables/", ALL), ("rm -rf tables", "tables/t1.tex"), ("mv tables old", ALL),
        ("unzip new.zip", ALL), ("tar xzf new.tgz", ALL))
    NEXT_TO_IT = (
        ("python3 export.py", "tables/t1.tex"), ("python3 loop.py", ALL), ("python3 scripts/up.py", "main.tex"),
        ("stata -b do an.do", "tables/t1.tex"), ("stata-mp -b do an", "tables/t1.tex"), ("stata-se -e do master.do", "tables/t1.tex"), ("Rscript an.R", "tables/t1.tex"),
        ("bash deploy.sh", ALL), ("./gen.sh", "tables/t1.tex"), ("python3 -m pkg.mk", "tables/t1.tex"),
        ("source env.sh; cp out/* $OUT/", "tables/t1.tex"),
        ("jupyter nbconvert --execute nb.ipynb", "main.tex"), ("cp -r out/. @/P/tables", "tables/t1.tex|tables/out/t1.tex"),
        ("git -C @/P pull", ALL), ("cd @/P && git pull", ALL), ("tar xf a.tar -C @/P", ALL), ("make -C @/P", "tables/t1.tex"),
        ("for s in train export; do python3 $s.py; done", "tables/t1.tex"),
        ("PYTHONPATH=. nohup python3 export.py > log.txt 2>&1 &", "tables/t1.tex"))
    CHECKS = ("python3 words.py", "./build.sh", "bash build.sh", "make main.pdf")
    HARMLESS = (
        ("P", "python3 hello.py"), ("P", "make clean"), ("P", "make -n"), ("P", "make nothing"), ("P", "bash -n sub.sh"),
        ("P", "git status"), ("P", "git add -A && git commit -m x && git push"), ("P", "git checkout -b new"),
        ("P", "git checkout -- notes.md"), ("P", "git log | head"), ("P", "sed -i s/a/b/ notes.md"), ("P", "find . -name '*.aux' -delete"),
        ("P", "find . -name '*.md' -exec sed -i s/a/b/ {} +"), ("P", "find build -type f -exec sed -i s/a/b/ {} +"),
        ("P", "cp ../C/figs/f.pdf figures/"), ("P", "cp -r ../C/figs figures/"),
        ("P", "rm -rf build"), ("P", "tar czf x.tgz ."), ("P", "npm test"), ("P", "echo hi > notes.md"), ("P", "python3 -c 'print(1)'"),
        ("P", "ls *.aux | xargs rm"), ("P", 'cat notes.md >> "$LOG"'), ("P", "touch notes.md"), ("P", "which latexmk"),
        ("C", "python3 train.py"), ("C", "./run.sh"), ("C", "bash run.sh && echo ok"), ("C", "pytest test_x.py"), ("C", "git pull"),
        ("C", "npm run build"), ("C", "black export.py"), ("C", "uv run ruff check export.py"), ("C", "python3 -m py_compile export.py"),
        ("C", "git add export.py && git commit -m x"), ("C", "chmod +x export.py"), ("C", "wc -l export.py"),
        ("C", "python3 gone.py"), ("C", "jupyter nbconvert --execute bad.ipynb"), ("C", "./tool"),
        ("C", "cp figs/f.pdf @/P/figures/"), ("C", "cd @/P && git status"), ("C", "cd @/P && make clean"))

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base = pathlib.Path(os.path.realpath(tmp.name))
        for name, text in cls.FILES.items():
            path = cls.base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.replace("@", cls.base.as_posix()) if name[0] == "C" else text, encoding="utf-8")
            path.chmod(0o755)
        for folder in "PC":
            (cls.base / folder / ".git").mkdir()

    def look(self, folder, command):
        """(kind, what it may write in the project)"""
        plan = cli._hook_plan({"tool_name": "Bash", "cwd": str(self.base / folder),
                               "tool_input": {"command": command.replace("@", self.base.as_posix())}})
        paper = self.base / "P"
        names = {cli._real_path(p) for p in (plan.paths if plan.whole and plan.anywhere else plan.written)}
        if plan.kind == "write" and plan.whole and (plan.here and plan.cwd == paper or any(
                w and paper in (p, *p.parents) for p, w in plan.folders)):
            return "write", self.ALL
        inside = {p.relative_to(paper).as_posix() for p in names if paper in p.parents}
        return plan.kind, inside if plan.kind == "write" else set()

    def test_what_it_changes_is_guarded(self):
        for folder, commands in (("P", self.IN_THE_PROJECT), ("C", self.NEXT_TO_IT)):
            for command, names in commands:
                with self.subTest(folder=folder, command=command):
                    self.assertEqual(self.look(folder, command), (
                        "write", names if names == self.ALL else set(names.split("|"))))

    def test_what_only_looks_or_compiles_is_a_check(self):
        for command in self.CHECKS:
            with self.subTest(command=command):
                self.assertEqual(self.look("P", command), ("read", set()))

    def test_everyday_commands_are_left_alone(self):
        for folder, command in self.HARMLESS:
            with self.subTest(folder=folder, command=command):
                plan = cli._hook_plan({"tool_name": "Bash", "cwd": str(self.base / folder),
                                       "tool_input": {"command": command.replace("@", self.base.as_posix())}})
                if folder == "P" or "@" in command:
                    self.assertIsNone(plan.kind)
                else:   # a script that touches the project, or nothing there
                    self.assertFalse([p for p in plan.paths if self.base / "P" in cli._real_path(p).parents])

    def test_a_script_that_is_too_big_or_no_file(self):
        big, pipe = self.base / "P/big.py", self.base / "P/pipe.py"
        big.write_text("open('main.tex', 'w')\n" + "#" * 400_000, encoding="utf-8")
        self.addCleanup(big.unlink)
        self.assertEqual(self.look("P", "python3 big.py"), (None, set()))
        if hasattr(os, "mkfifo"):   # reading it would wait for ever
            os.mkfifo(pipe)
            self.addCleanup(pipe.unlink)
            self.assertEqual(self.look("P", "python3 pipe.py"), (None, set()))

    def test_scripts_that_start_each_other(self):
        for name, text in (("a.sh", "bash b.sh\n"), ("b.sh", "bash a.sh\nsed -i s/a/b/ main.tex\n"),
                           ("one.py", "import two\n"), ("two.py", "import one\nopen('main.tex', 'w')\n"),
                           ("loop.mk", "a: b\n\tcp x main.tex\nb: a\n\tmake -f loop.mk\n")):
            (self.base / "P" / name).write_text(text, encoding="utf-8")
            self.addCleanup((self.base / "P" / name).unlink)
        for command in ("bash a.sh", "python3 one.py", "make -f loop.mk"):
            with self.subTest(command=command):
                kind, names = self.look("P", command)
                self.assertEqual(kind, "write")
                self.assertTrue(names == self.ALL or "main.tex" in names)


class ScriptShapeTests(unittest.TestCase):
    """More ways to write the scripts and commands of NoNameTests. The paper is in P, the code in C.
    `=` before a command: it runs in the paper. A file without a folder is one in C."""
    ALL = "all of the project"
    T1 = "tables/t1.tex"
    BASE = {"P/main.tex": "m", "P/sections/intro.tex": "i", "P/tables/t1.tex": "1", "P/tables/t2.tex": "2", "P/figures/a.pdf": "x",
            "P/notes.md": "n", "C/out/tables/t1.tex": "n", "C/out/tables/t2.tex": "n", "C/a.csv": "1", "C/figs/f.pdf": "x"}
    EXPORT = {"export.py": "open('@P/tables/t1.tex', 'w').write('x')\n"}
    TABLES = {"tables.do": 'esttab using "@P/tables/t1.tex", replace\n'}
    NOTEBOOK = '{"cells": [{"cell_type": "code", "source": ["%s"]}]}'

    # where a script says it is
    PLACES = (
        ("bash run.sh", {"run.sh": 'DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\npython3 "$DIR/export.py"\n', **EXPORT}, T1),
        ("bash s/run.sh", {"s/run.sh": 'cd "$(dirname "$0")"\npython3 ../export.py\n', **EXPORT}, T1),
        ("./run.sh", {"run.sh": 'DIR=$(cd "$(dirname "$0")" && pwd)\ncp $DIR/out/tables/t1.tex $DIR/../P/tables/\n'}, T1),
        ("bash run.sh", {"run.sh": 'cp out/tables/t1.tex "$(git rev-parse --show-toplevel)/../P/tables/"\n', ".git/HEAD": ""}, T1),
        ("PY=$(which python3); $PY export.py", EXPORT, T1), ("./run", {"run": "python3 export.py\n", **EXPORT}, T1),
        ("python3 s/up.py", {"s/up.py": "from pathlib import Path\nHERE = Path(__file__).parent\n"
                                        "(HERE / '..' / '..' / 'P' / 'main.tex').write_text('x')\n"}, "main.tex"),
        ("cd / && python3 @C/up.py", {"up.py": "import os\nHERE = os.path.dirname(os.path.abspath(__file__))\n"
                                               "open(os.path.join(HERE, '../P/main.tex'), 'w')\n"}, "main.tex"),
        ("papermill s/nb.ipynb o.ipynb", {"s/nb.ipynb": NOTEBOOK % "open('../../P/main.tex', 'w')"}, "main.tex"))
    # what else a script takes from its folder
    SOURCES = (
        ("stata -b do master.do", {"master.do": "".join(f"do s{i}.do\n" for i in range(20)) + "do tables.do\n",
                                   **{f"s{i}.do": "gen x = 1\n" for i in range(20)}, **TABLES}, T1),
        ("python3 a.py", {"a.py": "import big\nprint(len(open('@P/tables/t1.tex').read()))\n", "big.py": "# x\n" * 80_000}, T1),
        ("python3 rel.py", {"rel.py": "from pk.tables import run\nrun()\n", "pk/tables.py": "from .config import PAPER\nto_latex(PAPER / 'tables' / 't1.tex')\n",
                            "pk/config.py": "PAPER = Path('@P')\n"}, T1),
        ("python3 -m pk.tables", {"pk/tables.py": "from . import config\nto_latex(config.PAPER / 'tables' / 't1.tex')\n", "pk/config.py": "PAPER = Path('@P')\n"}, T1),
        ("PYTHONPATH=src python3 -m pk.export", {"src/pk/export.py": EXPORT["export.py"]}, T1),
        ("python3 a.py", {"a.py": "from lib import (\n    export)\nexport()\n", "lib.py": EXPORT["export.py"]}, T1),
        ("python3 s/a.py", {"s/a.py": "import sys\nsys.path.append('.')\nimport config\nto_latex(f'{config.PAPER}/tables/t1.tex')\n",
                            "config.py": "PAPER = '@P'\n"}, T1),
        ("python3 a.py", {"a.py": "import os\nos.system('python3 export.py --fast')\n", **EXPORT}, T1),
        ("python3 a.py", {"a.py": "for s in ['clean', 'export']:\n    subprocess.run(['python3', f'{s}.py'])\n", **EXPORT}, T1),
        ("python3 a.py", {"a.py": "cfg = yaml.safe_load(open('config.yaml'))\nto_latex(cfg['paper'] + '/tables/t1.tex')\n",
                          "config.yaml": "paper: @P   # the paper\n"}, T1),
        ("python3 a.py", {"a.py": "cfg = yaml.safe_load(open('config.yaml'))\nto_latex(cfg['paper'] + '/tables/t1.tex')\n",
                          "config.yaml": "paper: ../P\n"}, T1),
        ("python3 a.py", {"a.py": "load_dotenv()\nto_latex(os.environ['PAPER'] + '/tables/t1.tex')\n", ".env": "PAPER=@P\n"}, T1),
        ("source .env && cp out/tables/t1.tex $PAPER/tables/", {".env": "PAPER=@P\n"}, T1),
        ("stata -b do master.do", {"master.do": 'global code "@C"\nquietly do "$code/tables.do"\n', **TABLES}, T1),
        ("stata -b do master.do", {"master.do": "quietly do tables\n", **TABLES}, T1),
        ("stata -b do master.do", {"master.do": "do code/tables\n", "code/tables.do": TABLES["tables.do"]}, T1),
        ("stata-mp -q < tables.do", TABLES, T1),
        ("stata -b do x.do", {"x.do": 'global paper @P\nesttab using "$paper/tables/t1.tex", replace\n'}, ALL),
        ("Rscript a.R", {"a.R": 'source(here::here("code", "paths.R"))\nprint(xtable(m), file = file.path(paper, "tables", "t1.tex"))\n',
                         "code/paths.R": 'paper <- "@P"\n'}, T1),
        ("node a.js", {"a.js": "const c = require('./c')\nfs.writeFileSync(c.paper + '/tables/t1.tex', 'x')\n", "c.js": "exports.paper = '@P'\n"}, T1),
        ("jupyter execute nb.ipynb", {"nb.ipynb": NOTEBOOK % "%run export.py", **EXPORT}, T1),
        ("bash run.sh", {"run.sh": "".join(f"python3 s{i}.py\n" for i in range(20)) + "python3 export.py\n",
                         **{f"s{i}.py": "x = 1\n" for i in range(20)}, **EXPORT}, T1))
    # programs that run a script
    RUNNERS = (
        ('matlab -batch "make_tables"', {"make_tables.m": "writetable(t, '@P/tables/t1.tex')\n"}, T1),
        ("octave --eval make_tables", {"make_tables.m": "fopen('@P/tables/t1.tex', 'w')\n"}, T1),
        ("snakemake --cores 1", {"Snakefile": "rule a:\n    output: '@P/tables/t1.tex'\n    script: 'x.py'\n"}, T1),
        ("uv run --with black export.py", EXPORT, T1), ("uv run --env-file .env python export.py", {".env": "A=1\n", **EXPORT}, T1),
        ("jupyter nbconvert --execute a.ipynb b.ipynb", {"a.ipynb": NOTEBOOK % "1", "b.ipynb": NOTEBOOK % "open('@P/main.tex', 'w')"}, "main.tex"),
        ("=jupyter nbconvert --execute a.ipynb", {"P/a.ipynb": NOTEBOOK % "!sed -i.bak s/a/b/ main.tex"}, "main.tex"),
        ("make", {"Makefile": "include config.mk\nall: $(PAPER)/tables/t1.tex\n$(PAPER)/tables/t1.tex: export.py\n\tpython3 export.py\n",
                  "config.mk": "PAPER = @P\n", **EXPORT}, T1),
        ("make", {"Makefile": "SRC = t1.py\nall: $(SRC:%.py=../P/tables/%.tex)\n../P/tables/%.tex: %.py\n\tpython3 $< > $@\n"}, T1),
        ("make", {"Makefile": "N = t1\nall: $(patsubst %,../P/tables/%.tex,$(N))\n../P/tables/%.tex:\n\tcp out/tables/$*.tex $@\n"}, T1),
        ("make", {"Makefile": "all: $(foreach n,t1,$(n).x)\n%.x:\n\techo\nput:\n\tcp out/tables/t1.tex ../P/tables/\n"}, None),
        ("make", {"Makefile": "all: $(foreach n,t1,put-$(n))\nput-t1:\n\tcp out/tables/t1.tex ../P/tables/\n"}, T1),
        ("make", {"Makefile": ".ONESHELL:\nall:\n\tcd ../P\n\tcp ../C/out/tables/t1.tex tables/\n"}, T1))
    # copies
    COPIES = (
        ("cat > out/tables/t3.tex <<'E'\nx\nE\ncp -r out/tables/ @P/tables/", {}, ALL),
        ("python3 gen.py; cp out/tables/*.tex @P/tables/", {"gen.py": "x = 1\n", "P/tables/t3.tex": "3"}, "tables/t1.tex|tables/t2.tex|tables/t3.tex"),
        ("cp a.csv out/tables/t3.tex && for f in out/tables/*; do cp $f @P/tables/; done", {"P/tables/t3.tex": "3"}, "tables/t1.tex|tables/t2.tex|tables/t3.tex"),
        ("python3 gen.py; for f in out/tables/*.tex; do mv $f @P/tables/; done", {"gen.py": "x = 1\n", "P/tables/t3.tex": "3"}, "tables/t1.tex|tables/t2.tex|tables/t3.tex"),
        ("python3 gen.py; for f in out/tables/*; do cp -r $f @P/tables/; done", {"gen.py": "x = 1\n"}, ALL),
        ("python3 gen.py; cp -r out/tables/* @P/tables/", {"gen.py": "x = 1\n"}, ALL),
        ("git add -A && git commit -m x && mv out/tables/t1.tex @P/tables/", {}, "tables/t1.tex"),
        ("=git commit -qm x; mkdir -p new; cp notes.md new/ && cp *.tex new/", {}, "new/main.tex"),
        ("mkdir -p x && cp out/tables/*.tex @P/tables/", {}, "tables/t1.tex|tables/t2.tex"),
        ("python3 -c 'print(1)' > log.txt; cp out/tables/*.tex @P/tables/", {}, "tables/t1.tex|tables/t2.tex"),
        ("source env.sh; cp out/tables/* $TAB/", {"env.sh": "TAB=@P/tables\n"}, "tables/t1.tex|tables/t2.tex"),
        ("cp -r --parents out/tables @P/", {}, ALL), ("rsync -aR out/tables @P", {}, ALL),
        ("=source ../C/up.sh && grep -c m main.tex", {"up.sh": "cp out/tables/t1.tex @P/tables/t1.tex\n./gen\n"}, ALL),
        ("bash pub.sh @P", {"pub.sh": 'rsync -a out/tables/ "$1/tables/"\n'}, T1),
        ("put() { cp \"$1\" \"@P/tables/$2\"; }; put out/tables/t1.tex t1.tex", {}, ALL),
        ("find out/tables -type f | while read -r f; do cp \"$f\" \"@P/tables/$(basename \"$f\")\"; done", {}, ALL),
        ("=for f in $(git ls-files); do sed -i s/a/b/ $f; done", {}, ALL), ("=git ls-files | while read f; do sed -i s/a/b/ $f; done", {}, ALL),
        ("=grep -rl foo . | xargs sed -i s/foo/bar/", {}, ALL), ("=git ls-files | xargs sed -i s/a/b/", {}, ALL),
        # lists that may have LaTeX files in them, although no name in the command says so
        ("=find * -type f | xargs sed -i s/a/b/", {}, ALL), ("=for f in $(find sec* -type f); do sed -i s/a/b/ $f; done", {}, ALL),
        ("=fix() { find \"$1\" -type f | xargs sed -i s/a/b/; }; fix \"$D\"", {}, ALL),
        ("=git ls-files ':!*.pdf' | xargs sed -i s/a/b/", {}, ALL), ("=git ls-files -o -x '*.pdf' | xargs sed -i s/a/b/", {}, ALL),
        ("=for f in $(grep -v '^#' list.txt); do sed -i s/a/b/ $f; done", {"P/list.txt": "main.tex\n"}, ALL),
        ("cp -r $(find out -type d -name tables) @P/", {}, ALL), ("=find . -name '*.aux' | sed 's/aux$/tex/' | xargs sed -i s/a/b/", {}, ALL),
        ("=ls sections/*.md | while read -r f; do sed -i s/a/b/ $(dirname $f)/*; done", {"P/sections/a.md": ""}, ALL),
        # a branch with the name of a folder; `-e` says what is kept
        ("=git checkout docs", {"P/docs/a.md": ""}, ALL), ("=git clean -fd -e code", {"P/code/a.py": ""}, ALL),
        ("=find . ! -type d -name '*.tex' -delete", {}, ALL), ("=find . -type d -print -or -name '*.tex' -delete", {}, ALL),
        ("ln -sfn next latest && cp -r latest/tables/ @P/tables/; ls @P/main.tex", {"latest/tables/t1.tex": "", "next/tables/t3.tex": ""}, ALL),
        ("=rsync -a --remove-source-files sections/ bak/; ls main.tex", {}, "sections/intro.tex"),
        ("CODE=$(cat gen.py); python3 -c \"$CODE\" && cp -r out/tables @P/; ls @P/main.tex", {"gen.py": "x = 1\n"}, ALL),
        ("./sync.py", {"sync.py": "#!/usr/bin/env python3\nimport shutil\nshutil.copytree('out/tables', '@P/tables', dirs_exist_ok=True)\n"}, ALL))
    # what Python scripts do to the files that they name
    WRITES = ("open('main.tex', 'w').close()", "open('main.tex', mode='a')", "open('main.tex', encoding='utf-8', mode=how)", "open('main.tex', how)",
              "open(*args)  # main.tex", "Path('main.tex').open('w')", "Path('main.tex').open(how)", "import os\nos.replace('a', 'main.tex')",
              "from pathlib import Path\nPath('a').replace('main.tex')", "f = open\nf('main.tex', 'w')", "print('x', file=out)  # main.tex",
              "import importlib\nimportlib.import_module('x').go('main.tex')", "import os\nos.symlink('a', 'main.tex')",
              "import os\nf = os.fdopen(3, 'w')  # main.tex", "open(os.path.join('.', 'main.tex'), 'w')",
              "from pathlib import Path\nfor f in Path('new').iterdir():\n    f.replace(Path('.') / 'main.tex')")
    LOOKS = ("t = open('main.tex').read()", "t = open('main.tex', encoding='utf-8').read()", "open('main.tex', 'r', errors='ignore')", "open('main.tex', mode='rb')",
             "import re\nprint(re.findall('a', open('main.tex').read()))", "t = open('main.tex').read().replace('a', 'b').replace(str(1), f(2, 3))",
             "import sys\nprint('x', file=sys.stderr)  # main.tex", "# open the file main.tex\nprint(len(open('main.tex').read()))",
             "from pathlib import Path\nprint(Path('main.tex').read_text(encoding='utf-8'))", "import os\nopen(os.path.join('.', 'main.tex'), 'r')")
    NOTHING = (
        ("=python3 tab.py --help; jupyter nbconvert --to script nb.ipynb", {"P/nb.ipynb": NOTEBOOK % "open('main.tex', 'w')"}),
        ("jupyter lab nb.ipynb", {"nb.ipynb": NOTEBOOK % "open('@P/main.tex', 'w')"}), ("uvx ty check export.py", EXPORT),
        ("pytest --collect-only export.py", EXPORT), ("uv run pre-commit run --files export.py", EXPORT), ("snakemake -n", {"Snakefile": "open('@P/main.tex', 'w')\n"}),
        ("=python3 detect.py", {"P/detect.py": "for box in boxes:\n    out.write(box.cls)\n    print(box.cls, self.cls[0])\n"}),
        ("=git gc", {}), ("=git stash drop", {}), ("=git clean -n", {}), ("=git apply --check x.patch", {}), ("=git submodule status", {}),
        ("=git checkout -- code/", {"P/code/a.py": ""}), ("=git checkout code/", {"P/code/a.py": ""}), ("=git clean -fd code", {"P/code/a.py": ""}),
        ("=find code -name Makefile | xargs sed -i s/a/b/", {"P/code/a.py": ""}), ("=find code/* -type f | xargs sed -i s/a/b/", {"P/code/a.py": ""}),
        ("=rg --files code | xargs sed -i s/a/b/", {"P/code/a.py": ""}), ("./tool.py", {"tool.py": "#!/usr/bin/env python3\nprint(1)\n"}), ("=git restore code", {"P/code/a.py": ""}), ("=git lfs ls-files", {}),
        ("=git ls-files '*.py' | xargs sed -i s/a/b/", {}), ("=grep -rl --include='*.py' foo . | xargs sed -i s/foo/bar/", {}),
        ("=grep -rl foo code | xargs sed -i s/foo/bar/", {"P/code/a.py": ""}), ("=rg -l foo -t py | xargs sed -i s/foo/bar/", {}),
        ("=git ls-files '*.py' | grep -v test | xargs sed -i s/a/b/", {}), ("=fd -e py | xargs sed -i s/a/b/", {}),
        ("=sed -i s/a/b/ $(git ls-files '*.md')", {}), ("=for f in $(git ls-files '*.py'); do sed -i s/a/b/ \"$f\"; done", {}),
        ("=git ls-files '*.py' | while read f; do sed -i s/a/b/ \"$f\"; done", {}), ("=find . -type d -empty -delete", {}),
        ("bash figs.sh", {"figs.sh": "for f in figs/*; do cp \"$f\" @P/figures/; done\n"}), ("cp -r . ../bak/", {}))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = pathlib.Path(os.path.realpath(tmp.name))
        self.count = 0

    def fill(self, text):
        return text.replace("@P", (self.base / "P").as_posix()).replace("@C", (self.base / "C").as_posix())

    def look(self, command, files, tool="Bash"):
        """(kind, what the command may write in the paper)"""
        self.count += 1
        self.base = self.top / str(self.count)
        for name, text in {**self.BASE, **{n if n[:2] in ("P/", "C/") else "C/" + n: t for n, t in files.items()}}.items():
            path = self.base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.fill(text), encoding="utf-8")
            path.chmod(0o755)
        paper = self.base / "P"
        plan = cli._hook_plan({"tool_name": tool, "cwd": str(self.base / ("P" if command[0] == "=" else "C")),
                               "tool_input": {"command": self.fill(command.lstrip("="))}})
        inside = lambda p: paper in (p, *p.parents)  # noqa: E731
        if plan.kind == "write" and plan.whole and (plan.here and inside(plan.cwd) or any(w and inside(cli._real_path(p)) for p, w in plan.folders)):
            return "write", self.ALL
        names = {cli._real_path(p) for p in (plan.paths if plan.whole and plan.anywhere else plan.written)}
        names = {p.relative_to(paper).as_posix() for p in names if inside(p)}
        return ("write", names) if plan.kind == "write" and names else (plan.kind if plan.kind == "read" else None, None)

    def test_what_they_change_is_guarded(self):
        for group in ("PLACES", "SOURCES", "RUNNERS", "COPIES"):
            for command, files, names in getattr(self, group):
                with self.subTest(group=group, command=command, first=next(iter(files.values()), "")[:60]):
                    kind, got = self.look(command, files)
                    if names is None:   # the text does not say; it must not crash
                        continue
                    self.assertEqual(kind, "write")
                    if got != self.ALL:
                        self.assertNotEqual(names, self.ALL, got)
                        self.assertLessEqual(set(names.split("|")), got)

    def test_copies_of_known_files_stay_exact(self):
        for command, files, names in self.COPIES:
            if "|" in names:
                with self.subTest(command=command):
                    self.assertEqual(self.look(command, files), ("write", set(names.split("|"))))

    def test_a_folder_with_a_link_in_it(self):
        """`cp -r` follows it on some computers, so the copy may write other files, too."""
        self.look("ls", {"new/intro.tex": "n"})
        try:
            (self.base / "C/out/sections").symlink_to(self.base / "C/new", target_is_directory=True)
        except OSError:
            self.skipTest("no right to make links")
        command = self.fill("cp -r out/. @P/; ls @P/main.tex")
        plan = cli._hook_plan({"tool_name": "Bash", "cwd": str(self.base / "C"), "tool_input": {"command": command}})
        self.assertTrue(plan.whole and any(w and cli._real_path(p) == self.base / "P" for p, w in plan.folders), plan)

    def test_files_that_only_a_script_or_a_copy_has_are_all_guarded(self):
        """HookPlan.unseen and .derived: an earlier pull can have changed what the command does not name."""
        for command, files, unseen, named in (
                ("python3 export.py && head @P/tables/t1.tex", self.EXPORT, False, True), ("python3 export.py", self.EXPORT, False, False),
                ("python3 export.py && cp out/tables/t1.tex @P/tables/", self.EXPORT, False, True),
                ("python3 export.py $N && head @P/tables/t1.tex", self.EXPORT, True, True),
                ("python3 many.py && head @P/tables/t1.tex", {"many.py": "for n in names:\n    open(f'@P/tables/{n}.tex', 'w')\n"}, True, True),
                ("python3 gen.py && cp -r out/tables @P/ && cat @P/tables/t1.tex", {"gen.py": "x = 1\n"}, True, True),
                ("python3 gen.py && for f in @P/tables/*.tex; do head $f; done", {"gen.py": "x = 1\n"}, False, True)):
            with self.subTest(command=command):
                self.look(command, files)
                plan = cli._hook_plan({"tool_name": "Bash", "cwd": str(self.base / "C"), "tool_input": {"command": self.fill(command)}})
                self.assertEqual((plan.unseen, bool(set(plan.paths) - set(plan.derived))), (unseen, named))
        self.assertFalse([p for p, _ in plan.folders])   # the loop only reads there: `written` has to say it

    def test_what_changes_nothing_is_left_alone(self):
        for command, files in self.NOTHING:
            with self.subTest(command=command):
                self.assertNotEqual(self.look(command, files)[0], "write")

    def test_python_that_writes_and_python_that_looks(self):
        for texts, kind in ((self.WRITES, "write"), (self.LOOKS, "read")):
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(self.look("=python3 x.py", {"P/x.py": text + "\n"})[0], kind)
        long = "import json\n" + "t = open('main.tex').read()\n" * 300
        self.assertEqual(self.look("=python3 x.py", {"P/x.py": long})[0], "write")   # too many to look at

    def test_a_broken_notebook_does_not_stop_the_rest(self):
        for text in ("", "[]", "{}", '{"cells": [1]}', '{"cells": [{"cell_type": "code"}]}', '{"cells": [{"cell_type": "code", "source": null}]}',
                     '{"cells": 5}', "[" * 5000):
            with self.subTest(text=text[:50]):
                self.assertEqual(self.look("jupyter execute nb.ipynb; python3 export.py", {"nb.ipynb": text, **self.EXPORT}), ("write", {self.T1}))

    def test_many_and_long_scripts_are_quick(self):
        body = "".join(f"def f{i}(x):\n    return dict(a=x, b='text {i}')\n" for i in range(700))
        scripts = {"s.py": "from u import f1\n" + body + "open('@P/main.tex', 'w')\n", "u.py": body, "run.sh": "".join(f"python3 s.py {i}\n" for i in range(200))}
        blanks = {"Makefile": "all:\n\techo x\nabc" + " " * 40_000 + "x\n", "x.py": "from " + "." * 8000 + "\nopen('@P/main.tex')\n"}
        quotes = {"y.py": "x = open('@P/main.tex').read()\n" + ("y = x.replace(\"" + "\\\"" * 1000 + "\n") * 140}
        for command, files in (("bash run.sh", scripts), ("make; python3 x.py", blanks), ("python3 y.py", quotes)):
            with self.subTest(command=command):
                start = time.perf_counter()
                self.look(command, files)
                self.assertLess(time.perf_counter() - start, 5)

    def test_windows_scripts(self):
        """Backslashes, .ps1 and .bat files, as the hook reads them on Windows."""
        if os.name != "nt":   # there, pathlib knows the backslash
            places = hook_targets._Command.places
            patch = mock.patch.object(hook_targets._Command, "places", lambda self, value, dirs=None: places(self, value.replace("\\", "/"), dirs))
            patch.start()
            self.addCleanup(patch.stop)
        for command, files in (
                (".\\build.ps1", {"build.ps1": "python export.py\n", **self.EXPORT}),
                ("pwsh ./build.ps1", {"build.ps1": "$paper = '../P'\nCopy-Item -Recurse -Force out\\tables\\* \"$paper\\tables\"\n"}),
                ("powershell -ExecutionPolicy Bypass -File .\\build.ps1", {"build.ps1": "python \"$PSScriptRoot\\export.py\"\n", **self.EXPORT}),
                (".\\build.bat", {"build.bat": "@echo off\nset PAPER=..\\P\ncopy out\\tables\\t1.tex \"%PAPER%\\tables\\\"\n"}),
                (".\\build.bat", {"build.bat": "@echo off\ncall python %~dp0export.py\n", **self.EXPORT}),
                ('cmd /c "python export.py"', self.EXPORT), ("robocopy out\\tables ..\\P\\tables", {}),
                ("xcopy out\\tables ..\\P\\tables /E /Y", {}), ("Expand-Archive new.zip -DestinationPath ..\\P -Force", {}),
                ("Expand-Archive new.zip ..\\P -Force", {}), ("xcopy //E //Y out\\tables ..\\P\\tables", {})):
            with self.subTest(command=command):
                self.look(command, files)
                found = hook_targets._parse("PowerShell", command, self.base / "C", windows=True, named=False)
                self.assertTrue(found.writes)
                self.assertTrue({cli._real_path(p) for p in found.paths} & {self.base / "P" / self.T1} or found.whole and any(
                    w and self.base / "P" == cli._real_path(p) for p, w in found.folders.items()), found.paths)
        self.look("ls", {})   # these delete what the source does not have, or take the files away
        for command, folder in (("robocopy out\\tables ..\\P\\tables /MIR", "tables"), ("robocopy out\\tables ..\\P\\tables /E /PURGE", "tables"),
                                ("robocopy ..\\P\\sections bak /MOVE /E", "sections")):
            with self.subTest(command=command):
                found = hook_targets._parse("PowerShell", command + "; cat ..\\P\\main.tex", self.base / "C", windows=True)
                self.assertTrue(found.whole and any(w and self.base / "P" / folder == cli._real_path(p) for p, w in found.folders.items()), found.folders)
        self.look("ls", {"show.ps1": "Get-ChildItem out\nWrite-Host done\n"})
        self.assertFalse(hook_targets._parse("PowerShell", ".\\show.ps1", self.base / "C", windows=True, named=False).writes)


class DeleteExemptionTests(PlanCase):
    def deletes(self, command, tool="Bash"):
        return cli._pure_delete_targets(self.payload(command, tool=tool))

    def test_only_deletes(self):
        for command in ("rm old.tex", "# drop the stale copy\nrm old.tex", "rm old.tex # stale",
                        "rm old.tex && ls *.tex", "ls -la old.tex && rm old.tex", "[ -f old.tex ] && rm old.tex",
                        "test -f old.tex && rm old.tex", "if [ -f old.tex ]; then rm old.tex; fi",
                        "cat old.tex; rm old.tex", "git -C . rm old.tex", "find . -name old.tex -delete",
                        'for f in old.tex; do rm "$f"; done', "rm old.tex && latexmk -pdf main.tex",
                        "rm old.tex; rm x*.tex",
                        "git rm old.tex && git commit -m 'remove old.tex'", "rm ./sections/../old.tex",
                        "rm old.tex && sed -i s/a/b/ main.tex"):
            with self.subTest(command=command):
                self.assertEqual(self.deletes(command), {cli._path_key(self.paper / "old.tex")})
        self.assertTrue(self.deletes("Remove-Item old.tex", tool="PowerShell"))
        self.assertTrue(self.deletes("rm -rf sections; python3 hello.py"))

    def test_may_put_the_file_back(self):
        for command in ("rm old.tex # start over\necho x > old.tex", "rm old.tex; mv /tmp/old.tex .",
                        "rm old.tex; cp /tmp/a/old.tex ./", "rm old.tex; cp fig.pdf x.pdf",
                        "rm old.tex && echo x > old.tex",
                        "rm old.tex; git checkout .", "rm old.tex; git checkout -- old.tex",
                        "rm old.tex; git stash pop", "rm old.tex; python3 fix.py", "rm old.tex; touch old.tex",
                        "rm old.tex; sed -n 'wold.tex' notes.txt",
                        "rm old.tex; awk '/\"/ {next} {print > \"old.tex\"}' notes.txt",
                        "rm old.tex; for case in 1; do cp a old.tex; done",
                        "rm old.tex; cat a > \"$F.tex\"", "git add old.tex", "cat old.tex", "mv old.tex x.txt",
                        "rm notes.txt > old.tex", "echo 'rm old.tex'"):
            with self.subTest(command=command):
                self.assertEqual(self.deletes(command), set())


class ShownTests(PlanCase):
    def shown(self, command, tool="Bash", field="shown"):
        return {p.relative_to(self.paper).as_posix() for p in getattr(self.plan(command, tool=tool), field)}

    def test_printed_text(self):
        for command, names in (
                ("cat main.tex", {"main.tex"}), ("cat main.tex refs.bib", {"main.tex", "refs.bib"}),
                ("nl main.tex", {"main.tex"}),
                ("less main.tex", {"main.tex"}), ("bat main.tex", {"main.tex"}),
                ("sed -n 1,40p main.tex", {"main.tex"}), ("cat < main.tex", {"main.tex"}),
                ("cd sections && cat intro.tex", {"sections/intro.tex"}),
                ("(cd sections && cat intro.tex)", {"sections/intro.tex"}),
                ("for f in main.tex old.tex; do cat $f; done", {"main.tex", "old.tex"})):
            with self.subTest(command=command):
                self.assertEqual(self.shown(command), names)
        self.assertEqual(self.shown("Get-Content main.tex", "PowerShell"), {"main.tex"})

    def test_part_of_the_text(self):
        for command in ("head -50 main.tex", "tail main.tex", "grep -n foo main.tex", "cat main.tex | head -80"):
            with self.subTest(command=command):
                self.assertEqual(self.shown(command), set())
                self.assertEqual(self.shown(command, field="glimpsed"), {"main.tex"})

    def test_text_the_agent_does_not_see(self):
        for command in ("wc -w main.tex", "cat main.tex > /tmp/x", "cat main.tex | wc -l", "x=$(cat main.tex)",
                        "grep -c foo main.tex", "grep -l foo main.tex", "grep -q foo main.tex", "ls main.tex",
                        "sed -i s/a/b/ main.tex", "git diff main.tex", "latexmk main.tex", "echo main.tex",
                        "{ cat main.tex; } | wc", "grep main.tex notes.txt"):
            with self.subTest(command=command):
                self.assertEqual(self.shown(command) | self.shown(command, field="glimpsed"), set())


class FileToolTests(PlanCase):
    def file_plan(self, tool, **tool_input):
        return cli._hook_plan({"tool_name": tool, "cwd": str(self.paper), "tool_input": tool_input})

    def test_read_edit_write(self):
        path = self.paper / "main.tex"
        for tool, kind, shown, in_place in (("Read", "read", (path,), False), ("Edit", "write", (), True),
                                            ("Write", "write", (), False)):
            for name in (str(path), "main.tex"):
                with self.subTest(tool=tool, name=name):
                    self.assertEqual(self.file_plan(tool, file_path=name),
                                     hook_targets.HookPlan(kind, [path], None, (), False, shown, in_place,
                                                  written=(path,) if kind == "write" else ()))

    def test_grep(self):
        self.assertEqual(self.file_plan("Grep", pattern="x"), hook_targets.HookPlan("read", [], self.paper))
        folder = self.paper / "sections"
        self.assertEqual(self.file_plan("Grep", pattern="x", path=str(folder)),
                         hook_targets.HookPlan("read", [], None, folders=((folder, False),)))
        plan = self.file_plan("Grep", pattern="x", path="main.tex")
        self.assertEqual((plan.kind, plan.paths, plan.shown, plan.glimpsed),
                         ("read", [self.paper / "main.tex"], (), ()))
        plan = self.file_plan("Grep", pattern="x", path="main.tex", output_mode="content")
        self.assertEqual((plan.shown, plan.glimpsed), ((), (self.paper / "main.tex",)))
        self.assertIsNone(self.file_plan("Grep", pattern="x", path="notes.txt").kind)

    def test_names_no_file_can_have(self):
        for name in ("a" * 300 + ".tex", "a\0.tex", "~a\0/b.tex"):
            with self.subTest(name=name[:20]):
                self.assertEqual(self.file_plan("Edit", file_path=name).kind, None)
        self.assertEqual(self.file_plan("Edit", file_path="~nosuchuser0/a.tex").kind, "write")


class PatchTests(PlanCase):
    def patch_plan(self, *lines, tool="apply_patch"):
        text = "\n".join(("*** Begin Patch", *lines, "*** End Patch"))
        data = {"tool_name": tool, "cwd": str(self.paper), "tool_input": {"command": text}}
        return cli._hook_plan(data), cli._pure_delete_targets(data)

    def test_in_place(self):
        for lines, in_place in ((("*** Update File: main.tex", "@@", "-a", "+b"), True),
                                (("*** Delete File: old.tex",), True),
                                (("*** Add File: new.tex", "+x"), False),
                                (("*** Update File: old.tex", "*** Move to: new.tex"), False)):
            for tool in ("apply_patch", "Bash"):
                with self.subTest(lines=lines, tool=tool):
                    plan, _ = self.patch_plan(*lines, tool=tool)
                    self.assertEqual((plan.kind, plan.whole, plan.in_place), ("write", False, in_place))

    def test_indented_headers(self):
        plan, deletes = self.patch_plan("  *** Update File: main.tex", " *** Add File: new.tex",
                                        "\t*** Delete File: old.tex")
        self.assertEqual(plan.paths, [self.paper / n for n in ("main.tex", "new.tex", "old.tex")])
        self.assertEqual(deletes, set())
        _, deletes = self.patch_plan("*** Delete File: old.tex", " *** Update File: old.tex")
        self.assertEqual(deletes, set())
        _, deletes = self.patch_plan("*** Delete File: old.tex")
        self.assertEqual(deletes, {cli._path_key(self.paper / "old.tex")})

    def test_heredoc(self):
        for name in ("apply_patch", "applypatch"):
            plan = self.plan(f"{name} <<'EOF'\n*** Begin Patch\n*** Update File: main.tex\n@@\n"
                             "-it's\n+\\input{old.tex}\n*** End Patch\nEOF")
            self.assertEqual((plan.kind, plan.paths, plan.whole, plan.in_place),
                             ("write", [self.paper / "main.tex"], False, True))


class PlatformTests(PlanCase):
    def test_git_bash_drives(self):
        to = hook_targets._native_path
        self.assertEqual(to("/c/Users/x/main.tex", windows=True), "C:/Users/x/main.tex")
        self.assertEqual(to("/cygdrive/d/x", windows=True), "D:/x")
        self.assertEqual(to("/c", windows=True), "C:/")
        for name in ("/tmp/x", "/code/x", "c/x", "C:/x"):
            self.assertEqual(to(name, windows=True), name)
        self.assertEqual(to("/c/Users/x", windows=False), "/c/Users/x")

    def test_a_payload_may_name_a_drive_like_git_bash(self):
        native = hook_targets._native_path
        with mock.patch.object(hook_targets, "_native_path", lambda text: native(text, windows=True)):
            plan = hook_targets._hook_plan({"tool_name": "Edit", "cwd": "/d/work",
                                            "tool_input": {"file_path": "/c/Users/x/main.tex"}})
            self.assertEqual(plan.paths, [pathlib.Path("D:/work") / "C:/Users/x/main.tex"])

    def test_drives_are_mapped_for_bash_only(self):
        for ps, name in ((False, "C:/x/main.tex"), (True, "/c/x/main.tex")):
            command = hook_targets._Command(self.paper, ps=ps, windows=True)
            self.assertEqual(command.places("/c/x/main.tex"), [self.paper / name])

    def test_codex_reports_powershell_as_bash(self):
        runs = hook_targets._runs_powershell
        for command in ("Get-Content main.tex", "cat C:\\Users\\x\\main.tex", 'cat "$env:HOME/main.tex"'):
            self.assertTrue(runs("Bash", command, windows=True), command)
            self.assertFalse(runs("Bash", command, windows=False), command)
        for command in ("sed -i s/a/b/ main.tex", "sed -i 's/out-of-sample/x/' /c/p/main.tex",
                        "git commit -m 'New-Keynesian write-up of main.tex'",
                        "cat > /c/p/main.tex <<'EOF'\nLet \\( f:\\mathbb{R} \\) and Get-Content.\nEOF"):
            self.assertFalse(runs("Bash", command, windows=True), command)
        self.assertTrue(runs("PowerShell", "ls", windows=False))

    def on_windows(self, command):
        """The _Command for a "Bash" call on Windows, and the files it names with "/" for "\\"."""
        found = hook_targets._parse("Bash", self.fill(command), self.paper, windows=True)
        return found, {os.path.normpath(str(p).replace("\\", "/")) for p in found.paths}

    def test_backslash_paths_and_lists_are_read_both_ways(self):
        # PowerShell from Codex. Read as bash, the file would be ".main.tex".
        for command, names, writes in (
                ("cp ..\\new.tex .\\main.tex", "main.tex", True), ("copy new.tex .\\main.tex", "main.tex", True),
                ("mv new.tex .\\main.tex -Force", "main.tex", True), ("sc .\\main.tex 'a'", "main.tex", True),
                ("cp new.tex sections\\intro.tex", "sections/intro.tex", True),
                ("gc x.txt | sc sections\\intro.tex", "sections/intro.tex", True),
                ("'a' > .\\main.tex", "main.tex", True), ("@'\nIt's $a$\n'@ > .\\main.tex", "main.tex", True),
                ("cp new.tex $PWD\\main.tex", "main.tex", True), ("rm .\\old.tex", "old.tex", True),
                ("cat .\\main.tex", "main.tex", False), ("gc .\\sections\\intro.tex -Raw", "sections/intro.tex", False),
                ("rg foo .\\main.tex", "main.tex", False),
                # a list of files: in bash one name with a comma in it
                ("rm old.tex,main.tex", "old.tex|main.tex", True),
                ("del 'old.tex', 'main.tex'", "old.tex|main.tex", True),
                ("sc old.tex,main.tex 'x'", "old.tex|main.tex", True),
                ("gc main.tex, old.tex", "old.tex|main.tex", False),
                # bash, where the backslash quotes the next character
                ("cp a.tex New\\ Part/x\\_y.tex", "New Part/x_y.tex", True)):
            with self.subTest(command=command):
                found, paths = self.on_windows(command)
                self.assertLessEqual({os.path.normpath(str(p)) for p in self.paths(names)}, paths)
                self.assertEqual(found.writes, writes)
        found, _ = self.on_windows("cat .\\main.tex")
        self.assertIn("main.tex", {pathlib.PureWindowsPath(p).name for p in found.shown})
        self.assertTrue(self.on_windows("rm .\\old.tex")[0].edits_only)
        self.assertFalse(self.on_windows("cp a.tex .\\old.tex")[0].edits_only)
        # Files that only PowerShell sees, and the folder they go to.
        found, _ = self.on_windows("copy 'sections\\[xy]*.tex' . ; gc .\\main.tex")
        self.assertEqual((found.whole, found.anywhere, found.areas), (True, False, [self.paper]))

    def test_other_signs_of_powershell(self):
        for command in ('[IO.File]::WriteAllText("C:\\p\\main.tex", "x")', "@'\nIt's $a$\n'@ > 'C:\\p\\main.tex'",
                        "$t = 'x'\n[System.IO.File]::WriteAllText('C:\\p\\main.tex', $t)",
                        "sc (gi main.tex).FullName 'x'"):
            self.assertTrue(hook_targets._runs_powershell("Bash", command, windows=True), command)

    def test_two_angle_brackets_in_a_text_are_no_heredoc(self):
        for command in ("Set-Content .\\main.tex 'Il dit << bonjour >>.'", "@'\na << b\n'@ | Out-File .\\main.tex",
                        "(gc .\\main.tex) -replace 'a <<b','c' | Set-Content .\\main.tex",
                        "Copy-Item draft.tex .\\main.tex; Write-Output '1 << x'", "sc .\\main.tex '<<EOF'",
                        "@'\nL'ami << dit\n'@ | Set-Content .\\main.tex"):
            with self.subTest(command=command):
                found, paths = self.on_windows(command)
                self.assertTrue(found.writes)
                self.assertIn(os.path.normpath(str(self.paper / "main.tex")), paths)
        for command in ("cat > a.tex <<'E O F'\nGet-Content .\\main.tex\nE O F",
                        "cat > a.tex <<-EOF && ls\n\tSet-Content C:\\x\\main.tex\n\tEOF\n",
                        'git commit -m "$(cat <<\'EOF\'\nSet-Content in main.tex\nEOF\n)"'):
            with self.subTest(command=command):
                self.assertFalse(hook_targets._runs_powershell("Bash", command, windows=True))
                self.assertFalse(hook_targets._may_be_either(command))

    def test_ordinary_bash_on_windows_is_read_once(self):
        # Read as PowerShell, a loop that only reads would count as a write.
        for command in [*READS, *(row[0] for row in (*WRITES, *OUTSIDE))]:
            with self.subTest(command=command):
                self.assertFalse(hook_targets._runs_powershell("Bash", self.fill(command), windows=True)
                                 or hook_targets._may_be_either(self.fill(command)))

    def test_home_without_a_home_variable(self):
        with mock.patch.dict(os.environ), \
                mock.patch.object(hook_targets.os.path, "expanduser", lambda p: p.replace("~", self.paper.as_posix())):
            os.environ.pop("HOME", None)
            for command, tool in (('cat "$HOME/main.tex"', "Bash"), ("cat ${HOME}/main.tex", "Bash"),
                                  ('Get-Content "$HOME/main.tex"', "PowerShell")):
                with self.subTest(command=command):
                    self.assertEqual(self.plan(command, self.out, tool).paths, [self.paper / "main.tex"])


class LargeScriptTests(unittest.TestCase):
    def folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return pathlib.Path(tmp.name).resolve()

    def test_a_script_that_appends_files_to_files_needs_little_memory(self):
        top = self.folder()
        (top / "report.sh").write_text('out=$1; part=$2\necho x > "$out"\n' + 'cat "$part" >> "$out"\necho y >> "$out"\n' * 20)
        command = hook_targets._parse("Bash", "bash report.sh a.md b.md", top, named=False)
        self.assertLess(sum(len(t) for texts in command.scripts.values() for t in texts), 5 * hook_targets._MAX_SCRIPT)

    def test_a_make_rule_with_many_variables_and_a_comment(self):
        needs = " ".join(f"$(T{i})" for i in range(15))
        started = time.monotonic()
        recipes = hook_targets._make_recipes(f"paper: {needs}  # FAST=1; skips the bootstrap\n\tlatexmk main\n", ["paper"])
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertEqual(recipes, ["latexmk main"])

    def test_a_copy_into_a_folder_that_cannot_be_looked_at(self):
        top = self.folder()
        (top / ("main.t" + "ex")).write_text("x")
        command = "cp main.t" + 'ex "$@" -r ' + "9" * 300
        hook_targets._hook_plan({"tool_name": "Bash", "cwd": str(top), "tool_input": {"command": command}})


class SpeedTests(PlanCase):
    """A hook that runs into its time limit lets the write through."""
    LIMIT = 10 if os.name == "nt" else 5   # seconds; GitHub's Windows machines are about three times slower

    def test_large_commands(self):
        blob = base64.b64encode(random.Random(1).randbytes(300000)).decode()
        texts = {
            "macros": "\\alpha" * 5000, "one line of math": "\\frac{\\partial\\mathcal{L}}{\\partial\\theta}" * 1500,
            "base64": blob, "chinese": "\u6211\u4eec\u8bc1\u660e\u4e86\u4e00\u4e2a\u5b9a\u7406" * 9000,
            "double quotes": '"' * 20001, "single quotes": "'" * 20001, "parentheses": "(" * 20000,
            "substitutions": "$(" * 20000, "backticks": "`$(" * 10000, "braces": "{a,b}" * 5000,
            "stars": "*" * 20000 + ".tex", "backslashes": "\\" * 50001, "escaped quotes": '\\"x ' * 10000,
            "join-path": "(Join-Path a " * 5000, "changes of folder": "cd x;" * 5000,
            "find": "find -exec " * 5000, "arithmetic": "$((" * 20000, "sums": "$((1+(2)))" * 10000,
            "default values": "${a:-" * 20000 + "}" * 20000, "patterns": "!(a" * 20000,
            "groups": ".(a|" * 20000, "fd": "fd " * 20000, "extensions": ".{a," * 20000, "properties": "$a.b" * 20000,
        }
        forms = ("cat > main.tex <<'EOF'\n%s\nEOF", "python3 - <<'EOF'\n%s\nopen('main.tex')\nEOF",
                 'echo "%s" > main.tex', "echo %s > main.tex", "awk '%s' main.tex")
        for name, text in texts.items():
            for form in forms:
                for tool in ("Bash", "PowerShell"):
                    with self.subTest(text=name, form=form, tool=tool):
                        data = {"tool_name": tool, "cwd": str(self.paper), "tool_input": {"command": form % text}}
                        start = time.process_time()   # not slowed down by a busy test machine
                        plan = cli._hook_plan(data)
                        self.assertLess(time.process_time() - start, self.LIMIT)
                        self.assertEqual(plan.kind, "read" if form.startswith("awk") and not plan.whole else "write")

    def test_a_script_that_runs_again_and_again(self):
        for lines, run in (("cat main.tex\n" * 2000, "bash f; "), ("/a/ {print $1}\n" * 3000, "awk -f f main.tex; ")):
            with self.subTest(run=run):
                start = time.process_time()
                plan = self.plan(f"cat > f <<'E'\n{lines}E\n" + run * 2000)
                self.assertLess(time.process_time() - start, self.LIMIT)
                self.assertEqual((plan.kind, plan.whole), ("write", True))

    def test_the_file_after_a_blob_is_still_seen(self):
        command = f"echo {'QUJD' * 50000} | base64 -d > f.png && pdflatex main.tex"
        self.assertEqual(self.plan(command).paths, [self.paper / "main.tex"])


class AnyPayloadTests(PlanCase):
    """No payload of any shape may raise."""
    PIECES = ("cat cp mv rm sed -i find -exec {} \\; + git -C checkout xargs -I bash -c eval awk perl -pi -e tee "
              "python3 - << EOF <<< > >> >| < &> >& 2>&1 | || && & ; ;; ( ) { } [[ ]] $( ` \" ' \\ $' ${ $x ${x%.tex} "
              "x= x+=( $((1+2)) (( # if then fi for in do done while case esac function f() main.tex *.tex ~/a.tex "
              "~nosuch/a.tex / .. -- --out=a.tex -o apply_patch Set-Content -Path $env:HOME @' '@ @( <# #> "
              ".Replace( ForEach-Object % ? cd pushd popd mkdir {a,b}.tex {1..9999} [!a latexmk rg timeout sudo env "
              "read export").split() + ["\n", "\nEOF\n", "\0", "\ud800", " ", "\t", "*** Begin Patch\n",
                                        "*** Update File: a.tex\n", "a" * 300 + ".tex", "\u00e9.tex"]

    def command(self, rnd):
        if rnd.random() < 0.8:
            return rnd.choice(("", " ")).join(rnd.choices(self.PIECES, k=rnd.randint(0, 30)))
        return "".join(chr(rnd.choice((rnd.randrange(128), rnd.randrange(0x110000)))) for _ in range(60)) + ".tex"

    def test_random_commands(self):
        rnd = random.Random(20)
        for _ in range(1500):
            command = self.command(rnd)
            with self.subTest(command=command):
                for ps in (False, True):   # not through _hook_plan, which hides errors
                    hook_targets._Command(self.paper, ps=ps, windows=rnd.random() < 0.5).run(command)
                hook_targets._parse("Bash", command, self.paper, windows=True)

    def test_wrong_types(self):
        rnd = random.Random(21)
        odd = [None, True, 0, 1.5, "", "x", "\0", "a.tex", "~nosuch/a.tex", "\0.tex", "\ud800.tex", [], {}, [None],
               ["bash", "-lc", "cat main.tex"], [["a"], {}], {"command": 1}, "/" * 5000 + "a.tex"]
        tools = ["Bash", "PowerShell", "apply_patch", "Read", "Edit", "Write", "Grep", "Other", *odd]
        for _ in range(3000):
            value = rnd.choice(odd + [self.command(rnd)])
            data = rnd.choice([
                value, {"tool_name": rnd.choice(tools), "cwd": rnd.choice([str(self.paper), *odd]),
                        "tool_input": rnd.choice([value, {"command": value}, {"file_path": value}, {"path": value}])}])
            with self.subTest(data=data):
                plan = cli._hook_plan(data)
                self.assertIn(plan.kind, (None, "read", "write"))
                self.assertFalse((plan.whole or plan.in_place) and plan.kind != "write")
                for path in plan.paths:
                    cli._path_key(path)
                cli._pure_delete_targets(data)


if __name__ == "__main__":
    unittest.main()
